"""External persistent Constraint Ledger (CN fork P-178, ported from PR #286 P-078).

Superseded instructions and hard user constraints live outside summaries in ``state.db`` so
compaction preserves what still binds the work. Entries are written ONLY from authenticated
``role="user"`` turns (deterministic post-turn extraction, no LLM), scanned through the memory
threat-pattern sanitizer, length-capped, and surfaced transparently. The ledger is injected as a
compact ``<constraint_ledger>`` block at compaction and into delegated child briefs, never from
tool output or assistant prose.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterable, Iterator, Optional

logger = logging.getLogger(__name__)

KINDS = frozenset({"correction", "constraint", "open_question"})
MAX_ENTRY_CHARS = 500
_MAX_MESSAGE_CHARS = 2000
_MAX_ENTRIES_PER_MESSAGE = 3
_DEDUPE_WINDOW_SECONDS = 600.0
_DEDUPE_MAX = 512

_dedupe_lock = threading.Lock()
_recent_extractions: OrderedDict[tuple[str, str], float] = OrderedDict()

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+|\n+")
_CORRECTION_EN_RE = re.compile(
    r"\b(actually|instead|rather than|correction|i meant|not\s+.+\s+but)\b",
    re.IGNORECASE,
)
_CONSTRAINT_EN_RE = re.compile(
    r"\b(don'?t|do not|never|must|always|remember|make sure|ensure)\b",
    re.IGNORECASE,
)
_CORRECTION_ZH = ("不是", "而是", "错了", "应该是", "其实")
_CONSTRAINT_ZH = ("不要", "别", "必须", "记住", "一定要", "禁止", "务必")
_QUESTION_MARKERS = ("open question", "unclear", "unsure", "tbd", "未定", "不确定", "待定")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_expiry(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    return str(value).strip() or None


def _is_compute_worker() -> bool:
    """True in a compute-only managed worker, which must never open canonical state.db."""
    from agent.runtime_session_store import is_worker_process

    return bool(is_worker_process())


@contextmanager
def _store_holder(*, read_only: bool = False) -> Iterator[Any]:
    """Yield the SQLite StoreHolder for the current profile's state.db (None when missing)."""
    if _is_compute_worker():
        yield None
        return
    from hermes_constants import get_hermes_home
    from hermes_state_turns import _holder
    from persistence_assembly import open_persistence, open_persistence_reader, profile_scope

    db_path = get_hermes_home() / "state.db"
    if read_only and not db_path.exists():
        yield None
        return
    if read_only:
        with open_persistence_reader(db_path) as handle:
            yield _holder(handle)
        return
    handle = open_persistence(profile_scope())
    try:
        yield _holder(handle)
    finally:
        _close_store(handle)


def _close_store(handle: Any) -> None:
    if handle is None:
        return
    try:
        handle.close()
    except Exception:  # health: allow BLE001, S110 -- best-effort close of a handle we are done with
        pass


def _sanitize_content(content: Any) -> str:
    """Stripped, length-capped content that passes the strict memory threat scanner ("" rejects)."""
    if not isinstance(content, str):
        return ""
    text = content.strip()
    if not text:
        return ""
    try:
        from tools.memory_tool_store import _scan_memory_content

        if _scan_memory_content(text):
            return ""
    except Exception:
        logger.debug("constraint ledger threat scan unavailable; failing closed", exc_info=True)
        return ""
    if len(text) > MAX_ENTRY_CHARS:
        text = text[: MAX_ENTRY_CHARS - 1].rstrip() + "…"
    return text


def add_entry(
    session_id: str,
    kind: str,
    content: str,
    *,
    space_key: str = "",
    expires_when: Any = None,
    supersedes_id: Optional[int] = None,
) -> int:
    """Insert an active ledger entry; returns its row id (0 when rejected/empty/invalid)."""
    if not session_id or kind not in KINDS:
        return 0
    text = _sanitize_content(content)
    if not text:
        return 0
    now = _now_iso()
    expires = _normalize_expiry(expires_when)
    try:
        with _store_holder(read_only=False) as holder:
            if holder is None:
                return 0

            def _do(conn):
                if supersedes_id is not None:
                    conn.execute(
                        "UPDATE constraint_ledger SET status='superseded', closed_reason='superseded', "
                        "updated_at=? WHERE session_id=? AND id=? AND status='active'",
                        (now, str(session_id), int(supersedes_id)),
                    )
                cur = conn.execute(
                    "INSERT INTO constraint_ledger (session_id, space_key, kind, content, status, "
                    "expires_when, supersedes_id, closed_reason, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'active', ?, ?, NULL, ?, ?)",
                    (
                        str(session_id),
                        str(space_key or ""),
                        kind,
                        text,
                        expires,
                        int(supersedes_id) if supersedes_id is not None else None,
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid or 0)

            return int(holder._execute_write(_do) or 0)
    except Exception:
        logger.debug("constraint ledger add_entry failed", exc_info=True)
        return 0


def close_entry(session_id: str, entry_id: int, reason: str = "closed") -> int:
    """Close an active entry (returns rows changed; 0 when missing or already closed)."""
    if not session_id or _is_compute_worker():
        return 0
    from hermes_constants import get_hermes_home

    if not (get_hermes_home() / "state.db").exists():
        return 0
    try:
        with _store_holder(read_only=False) as holder:
            if holder is None:
                return 0
            return int(
                holder._write_rowcount(
                    "UPDATE constraint_ledger SET status='closed', closed_reason=?, updated_at=? "
                    "WHERE session_id=? AND id=? AND status='active'",
                    (str(reason or "closed"), _now_iso(), str(session_id), int(entry_id)),
                )
            )
    except Exception:
        logger.debug("constraint ledger close_entry failed", exc_info=True)
        return 0


def expire_due(session_id: str, now: Optional[datetime] = None) -> int:
    """Mark active entries whose ``expires_when`` has passed as expired (returns rows changed)."""
    if not session_id or _is_compute_worker():
        return 0
    from hermes_constants import get_hermes_home

    if not (get_hermes_home() / "state.db").exists():
        return 0
    ref = now if now is not None else datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    stamp = ref.astimezone(UTC).isoformat()
    try:
        with _store_holder(read_only=False) as holder:
            if holder is None:
                return 0
            return int(
                holder._write_rowcount(
                    "UPDATE constraint_ledger SET status='expired', "
                    "closed_reason=COALESCE(closed_reason, 'expired'), updated_at=? "
                    "WHERE session_id=? AND status='active' AND expires_when IS NOT NULL AND expires_when <= ?",
                    (stamp, str(session_id), stamp),
                )
            )
    except Exception:
        logger.debug("constraint ledger expire_due failed", exc_info=True)
        return 0


def active_entries(session_id: str, *, space_key: str = "", max_tokens: int = 500) -> list[dict[str, Any]]:
    """Active, non-expired entries newest first, open questions last, capped by chars/4 tokens."""
    if not session_id:
        return []
    try:
        limit_tokens = int(max_tokens)
    except (TypeError, ValueError):
        limit_tokens = 500
    if limit_tokens <= 0:
        return []
    try:
        with _store_holder(read_only=True) as holder:
            if holder is None:
                return []
            rows = holder._read_all(
                "SELECT id, session_id, space_key, kind, content, status, expires_when, "
                "supersedes_id, closed_reason, created_at, updated_at FROM constraint_ledger "
                "WHERE session_id=? AND space_key=? AND status='active' "
                "AND (expires_when IS NULL OR expires_when > ?) ORDER BY id DESC",
                (str(session_id), str(space_key or ""), _now_iso()),
            )
            ordered = [dict(r) for r in rows if dict(r).get("kind") != "open_question"]
            ordered += [dict(r) for r in rows if dict(r).get("kind") == "open_question"]
    except Exception:
        logger.debug("constraint ledger active_entries failed", exc_info=True)
        return []
    out: list[dict[str, Any]] = []
    used = 0
    for row in ordered:
        cost = math.ceil(len(str(row.get("content") or "")) / 4)
        if used + cost > limit_tokens:
            continue
        out.append(row)
        used += cost
    return out


def render_ledger_block(entries: Iterable[dict[str, Any]]) -> str:
    """Compact ``<constraint_ledger>`` text block; empty entries render ``""``."""
    rows = [e for e in (entries or []) if isinstance(e, dict) and str(e.get("content") or "").strip()]
    if not rows:
        return ""
    lines = ["<constraint_ledger>"]
    for entry in rows:
        kind = str(entry.get("kind") or "constraint")
        content = str(entry.get("content") or "").strip()
        suffix = " (unresolved)" if kind == "open_question" else ""
        lines.append(f"- [{kind}] {content}{suffix}")
    lines.append("</constraint_ledger>")
    return "\n".join(lines)


def _looks_like_pasted_untrusted(text: str) -> bool:
    if "```" in text and len(text) > 600:
        return True
    if len(text.splitlines()) > 25:
        return True
    lowered = text.lower()
    return any(
        tag in lowered
        for tag in ("<tool_output", "<tool_result", "</tool_result>", "begin tool output", "[tool output]")
    )


def _classify_sentence(sentence: str) -> Optional[str]:
    low = sentence.lower()
    if any(marker in low for marker in _QUESTION_MARKERS) and (
        "?" in sentence
        or "？" in sentence
        or any(m in low for m in ("unclear", "tbd", "未定", "不确定", "待定"))
    ):
        return "open_question"
    if _CORRECTION_EN_RE.search(sentence) or any(m in sentence for m in _CORRECTION_ZH):
        return "correction"
    if _CONSTRAINT_EN_RE.search(sentence) or any(m in sentence for m in _CONSTRAINT_ZH):
        return "constraint"
    return None


def _dedupe_seen(session_id: str, digest: str) -> bool:
    now = time.monotonic()
    with _dedupe_lock:
        entry_key = (session_id, digest)
        seen_at = _recent_extractions.get(entry_key)
        if seen_at is not None and now - seen_at <= _DEDUPE_WINDOW_SECONDS:
            _recent_extractions.move_to_end(entry_key)
            return True
        _recent_extractions[entry_key] = now
        _recent_extractions.move_to_end(entry_key)
        while len(_recent_extractions) > _DEDUPE_MAX:
            _recent_extractions.popitem(last=False)
    return False


def extract_from_user_message(session_id: str, text: Any, *, role: str = "user") -> int:
    """Deterministic conservative extraction of constraints/corrections from ONE user message.

    Only authenticated ``role="user"`` text qualifies (passing a message dict with another role,
    or a non-user ``role=``, adds nothing). Skips messages > 2,000 chars or pasted-tool-output
    shaped text, caps at 3 entries, is idempotent per message and rejects threat-pattern content.
    Returns the number of entries added.
    """
    if isinstance(text, dict):
        role = str(text.get("role") or "")
        content = text.get("content")
        if isinstance(content, list):
            from session_rules.turns import flatten_message_text

            text = flatten_message_text(content)
        else:
            text = content
    if role != "user" or not session_id or not isinstance(text, str):
        return 0
    body = text.strip()
    if not body or len(body) > _MAX_MESSAGE_CHARS or _looks_like_pasted_untrusted(body):
        return 0
    digest = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()
    if _dedupe_seen(str(session_id), digest):
        return 0
    candidates: list[tuple[str, str]] = []
    for sentence in _SENTENCE_SPLIT_RE.split(body):
        piece = " ".join(sentence.split()).strip()
        if len(piece) < 4:
            continue
        kind = _classify_sentence(piece)
        if kind is None:
            continue
        sanitized = _sanitize_content(piece)
        if sanitized:
            candidates.append((kind, sanitized))
        if len(candidates) >= _MAX_ENTRIES_PER_MESSAGE:
            break
    if not candidates:
        return 0
    existing: set[str] = set()
    try:
        with _store_holder(read_only=True) as holder:
            if holder is not None:
                rows = holder._read_all(
                    "SELECT content FROM constraint_ledger WHERE session_id=? AND status='active'",
                    (str(session_id),),
                )
                existing = {str(r["content"]) for r in rows}
    except Exception:
        logger.debug("constraint ledger existing-entry lookup failed", exc_info=True)
    added = 0
    for kind, content in candidates:
        if content in existing:
            continue
        if add_entry(str(session_id), kind, content) > 0:
            added += 1
            existing.add(content)
    return added


def maybe_extract_from_turn(session_id: Any, text: Any, *, enabled: bool, vetoed: bool = False) -> int:
    """Post-turn hook: extract only when config enables it, the turn was not vetoed, and it had user text; never raises."""
    if vetoed or not enabled or not session_id:
        return 0
    try:
        return extract_from_user_message(str(session_id), text)
    except Exception:
        logger.debug("constraint ledger post-turn extraction failed", exc_info=True)
        return 0
