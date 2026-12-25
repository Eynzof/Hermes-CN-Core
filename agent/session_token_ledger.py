"""Per-session token ledger joined with objective verification evidence.

Reports local efficiency metrics without telemetry:

* raw token traffic = uncached input + cache_read + cache_write + output across the
  session and every descendant session (main loop + aux tasks + delegated children);
* weighted tokens = uncached_input + 0.2 * cache_read + 4 * output;
* outcomes derived from ``$HERMES_HOME/verification_evidence.db`` (objective test /
  lint / typecheck / build exit status recorded by the terminal tool, never self-report).

Verification events are grouped by workspace ``root`` across the session's lineage; a root
whose latest event passed counts as one verified success (a failed latest event counts as
failed). A session with no passing verification event reports
``tokens_per_verified_success = None``.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from hermes_constants import get_hermes_home
from hermes_state_usage import (
    count_lineage_user_turns,
    empty_usage,
    has_usage_source,
    session_lineage_ids,
    session_usage_breakdown,
)


@dataclass(frozen=True)
class SessionLedger:
    session_id: str
    usage: dict
    total_tokens: int
    weighted_tokens: float
    uncached_tokens: int
    cost_usd: float
    turns: int
    verified_turns: int
    tokens_per_verified_success: float | None
    outcomes: dict[str, int]


def _empty_usage() -> dict[str, Any]:
    return empty_usage()


def _verification_events(lineage: list[str]) -> list[dict[str, Any]]:
    if not lineage:
        return []
    from agent.runtime_session_store import is_worker_process

    if is_worker_process():
        return []
    path = get_hermes_home() / "verification_evidence.db"
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            marks = ",".join("?" * len(lineage))
            rows = conn.execute(
                f"SELECT id, session_id, root, status, kind, created_at FROM verification_events "
                f"WHERE session_id IN ({marks}) ORDER BY id",
                lineage,
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]
    except (sqlite3.Error, OSError):
        return []


def _outcomes(events: list[dict[str, Any]], turns: int) -> tuple[int, int, dict[str, int]]:
    by_root: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_root.setdefault(str(event.get("root") or ""), []).append(event)
    verified_roots: set[str] = set()
    failed_roots: set[str] = set()
    for root, rows in by_root.items():
        latest = max(rows, key=lambda r: int(r.get("id") or 0))
        if str(latest.get("status") or "") == "passed":
            verified_roots.add(root)
        else:
            failed_roots.add(root)
    verified = len(verified_roots)
    failed = len(failed_roots)
    unverified = max(0, turns - verified - failed) if turns > 0 else 0
    outcomes = {"verified_success": verified, "unverified": unverified, "failed": failed, "interrupted": 0}
    return verified, failed, outcomes


def build_session_ledger(
    session_id: str, *, session_db: Any = None, persistence: Any = None, include_children: bool = True,
) -> SessionLedger:
    """Build the ledger for *session_id* (opens the default ``state.db`` read-only when omitted)."""
    if has_usage_source(persistence):
        source = persistence
    elif has_usage_source(session_db):
        source = session_db
    else:
        source = get_hermes_home() / "state.db"

    usage = session_usage_breakdown(source, session_id, include_children=include_children)
    lineage = session_lineage_ids(source, session_id) if include_children else [session_id]
    total = usage.get("total") or _empty_usage()
    total_tokens = int(
        (total.get("input_tokens") or 0) + (total.get("cache_read_tokens") or 0)
        + (total.get("cache_write_tokens") or 0) + (total.get("output_tokens") or 0)
    )
    uncached = int(total.get("input_tokens") or 0)
    weighted = float(
        uncached + 0.2 * int(total.get("cache_read_tokens") or 0)
        + 4.0 * int(total.get("output_tokens") or 0)
    )
    turns = count_lineage_user_turns(source, lineage)
    events = _verification_events(lineage)
    verified_turns, _failed, outcomes = _outcomes(events, turns)
    tokens_per = (float(total_tokens) / verified_turns) if verified_turns > 0 else None
    return SessionLedger(
        session_id=session_id,
        usage=usage,
        total_tokens=total_tokens,
        weighted_tokens=weighted,
        uncached_tokens=uncached,
        cost_usd=round(float(total.get("cost_usd") or 0.0), 8),
        turns=turns,
        verified_turns=verified_turns,
        tokens_per_verified_success=tokens_per,
        outcomes=outcomes,
    )


def format_session_ledger(ledger: SessionLedger) -> str:
    """Short text block for ``hermes insights`` / usage surfaces."""
    tps = (f"{ledger.tokens_per_verified_success:,.1f}"
           if ledger.tokens_per_verified_success is not None else "n/a (no verified success)")
    return "\n".join([
        f"  Session ledger ({ledger.session_id}):",
        f"    Tokens: {ledger.total_tokens:,} raw | {ledger.weighted_tokens:,.0f} weighted | "
        f"{ledger.uncached_tokens:,} uncached | ~${ledger.cost_usd:.4f}",
        f"    Turns: {ledger.turns:,} | verified successes: {ledger.verified_turns:,} | "
        f"tokens/verified success: {tps}",
        f"    Outcomes: {ledger.outcomes}",
    ])


__all__ = [
    "SessionLedger",
    "build_session_ledger",
    "format_session_ledger",
]
