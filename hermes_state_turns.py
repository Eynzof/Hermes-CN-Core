"""Turn identity on persisted history + failed-turn records (CN fork P-100).

The gateway stamps every live event of a turn with ``turn_id`` / ``message_id``
(``tui_gateway.event_envelope``). This module gives ``state.db`` the same
identity so a client can merge live events and history by id instead of by
text:

* :func:`tag_turn_messages` labels the message rows a turn wrote. The labels
  live inside ``display_metadata`` (``turn_id``, ``message_id``, the prompt's
  ``client_message_id`` and the ``session_seq`` watermark), which every reader
  already decodes and the model-facing copy already strips, so no column,
  migration or model-context change is involved. History reads return them
  at the top level of every row (:func:`promote_turn_identity`).
* :func:`open_turn_identities` gives a history read the same labels for the
  turn that is still running (P-153), without writing anything.
* :func:`record_turn_failure` stores a failed turn in the ``turn_failures``
  table. It is deliberately NOT a ``messages`` row: model context,
  compression, FTS, message counts and exports never see it, and older
  runtimes simply ignore the table.
* :func:`get_turn_failures` / :func:`merge_turn_failures` let the history
  reads (REST ``/api/sessions/{id}/messages`` and RPC ``session.history``,
  both opt-in via ``include_failed_turns``) return each failure as a message with
  ``status: "error"`` and ``error_type``, positioned after the last row the
  session had when the turn failed.

Every function here is advisory: a missing table, a fake or read-only store,
or a locked database degrades to "no record", never to an exception in the
turn path or a failed history read.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

TURN_ERROR_DISPLAY_KIND = "turn_error"

# Top-level identity keys every history row carries (None when unknown).
ROW_IDENTITY_KEYS = (
    "turn_id",
    "message_id",
    "client_message_id",
    "session_seq",
    "seq_epoch",
    "seq_session_id",
)
_SEQ_KEYS = ("session_seq", "seq_epoch", "seq_session_id")


def _holder(db: Any) -> Any:
    """[CN-fork] P-100: the object that runs raw SQL for ``db``.

    Upstream v0.23 split the old ``SessionDB`` into a ``Persistence`` handle that
    forwards only the storage interface; the SQLite ``StoreHolder`` (which owns
    ``_read_ctx`` / ``_execute_write``) sits behind ``_bound_store().holder()``.
    Accept either the holder itself, an ``SQLiteStore`` or a ``Persistence``
    handle so callers can keep passing whatever store they hold.
    """
    if hasattr(db, "_read_ctx") and hasattr(db, "_execute_write"):
        return db
    # ``hermes_state.SessionDB`` (the compat facade) keeps its store handle in ``_store``.
    inner = getattr(db, "_store", None)
    if inner is not None and inner is not db and type(db).__name__ == "_SessionDB":
        return _holder(inner)
    store = db
    bound = getattr(db, "_bound_store", None)
    if callable(bound):
        store = bound()
    holder = getattr(store, "holder", None)
    if callable(holder):
        return holder()
    raise TypeError(f"hermes_state_turns: no SQLite holder behind {type(db).__name__}")


def _seq_fields(seq: Optional[dict[str, Any]]) -> dict[str, Any]:
    """``{session_seq, seq_epoch, seq_session_id}`` with empty values dropped."""
    if not isinstance(seq, dict):
        return {}
    return {key: seq[key] for key in _SEQ_KEYS if seq.get(key) not in (None, "")}


def assistant_message_id(turn_id: str) -> str:
    """The turn's assistant message: what every live event of the turn updates."""
    return f"{turn_id}:assistant"


def user_message_id(turn_id: str, index: int = 0) -> str:
    """The turn's ``index``-th human-authored prompt (0 = the one that started it)."""
    return f"{turn_id}:user" if index == 0 else f"{turn_id}:user:{index}"

# Error text → error_type when the structured descriptor (agent.error_surface:
# {layer, code, retryable}) is missing or only says "unknown" — e.g. a custom
# endpoint's "HTTP 401: missing or wrong API key" comes back without a
# classified failure_reason. Values reuse the FailoverReason names.
_HTTP_STATUS_RE = re.compile(r"\b(?:HTTP|status(?:_code)?|error code)[\s:=/]*([45]\d\d)\b", re.IGNORECASE)
_HTTP_STATUS_TYPES = {
    400: "format_error",
    401: "auth",
    402: "billing",
    403: "auth",
    404: "model_not_found",
    408: "timeout",
    413: "payload_too_large",
    429: "rate_limit",
    500: "server_error",
    502: "server_error",
    503: "overloaded",
    504: "timeout",
    529: "overloaded",
}
_TEXT_ERROR_TYPES = (
    ("declared by multiple configured providers", "provider_ambiguous"),
    ("timed out", "timeout"),
)


def _decode_meta(raw: Any) -> Optional[dict[str, Any]]:
    if raw in (None, ""):
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _decode_text(db: Any, raw: Any) -> Any:
    decode = getattr(type(db), "_decode_content", None)
    if callable(decode):
        try:
            return decode(raw)
        except Exception:
            return raw
    return raw


def _is_user_ask(role: str, content: Any, display_kind: Any, meta: dict[str, Any]) -> bool:
    """True for a human-authored prompt row (not a marker or scaffolding)."""
    if role != "user":
        return False
    try:
        from agent.context_compressor import user_originated_turn_view

        return (
            user_originated_turn_view(
                {
                    "role": role,
                    "content": content,
                    "display_kind": display_kind,
                    "display_metadata": meta,
                }
            )
            is not None
        )
    except Exception:
        return not display_kind


def max_message_id(db: Any, session_id: str) -> int:
    """Newest message row id of ``session_id`` (0 when it has none)."""
    with _holder(db)._read_ctx() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _turn_row_labels(
    db: Any,
    conn: sqlite3.Connection,
    session_ids: list[str],
    turn_id: str,
    after_id: int,
    min_timestamp: Optional[float],
    client_message_id: Optional[str],
) -> list[tuple[int, dict[str, Any], dict[str, Any]]]:
    """``(row id, stored metadata, identity)`` of the rows ``turn_id`` wrote.

    The one place that decides which rows a turn owns and what they are called:
    :func:`tag_turn_messages` stores the answer when the turn ends and
    :func:`open_turn_identities` returns the same answer while it runs. A row
    another turn labelled is left out; one this turn already labelled is
    returned with its stored identity.
    """
    placeholders = ",".join("?" for _ in session_ids)
    rows = conn.execute(
        "SELECT id, role, content, display_kind, display_metadata, timestamp "
        f"FROM messages WHERE session_id IN ({placeholders}) AND id > ? "
        "AND _compressed_summary = 0 ORDER BY id",
        (*session_ids, int(after_id)),
    ).fetchall()
    from persistence.conversation.messages import QUEUED_PROMPT_METADATA_KEY

    asks = 0
    found = []
    for row in rows:
        meta = _decode_meta(row["display_metadata"])
        # A prompt queued behind this turn is stored at once but belongs to the next one (P-153).
        if meta is None or meta.get(QUEUED_PROMPT_METADATA_KEY):
            continue
        if meta.get("turn_id"):
            if meta["turn_id"] == turn_id:
                found.append((int(row["id"]), meta, {
                    k: meta[k] for k in ROW_IDENTITY_KEYS if meta.get(k) not in (None, "")}))
            continue
        if min_timestamp is not None and float(row["timestamp"] or 0) < min_timestamp:
            continue
        role = str(row["role"] or "")
        identity: dict[str, Any] = {"turn_id": turn_id}
        if _is_user_ask(role, _decode_text(db, row["content"]), row["display_kind"], meta):
            identity["message_id"] = user_message_id(turn_id, asks)
            if asks == 0 and client_message_id:
                identity["client_message_id"] = client_message_id
            asks += 1
        elif role in ("assistant", "tool"):
            identity["message_id"] = assistant_message_id(turn_id)
        else:
            identity["message_id"] = f"{turn_id}:{role or 'row'}:{row['id']}"
        found.append((int(row["id"]), meta, identity))
    return found


def tag_turn_messages(
    db: Any,
    session_ids: Iterable[str],
    turn_id: str,
    *,
    after_id: int,
    min_timestamp: Optional[float] = None,
    client_message_id: Optional[str] = None,
    seq: Optional[dict[str, Any]] = None,
) -> int:
    """Label rows newer than ``after_id`` with ``turn_id`` / ``message_id``.

    ``message_id`` follows the live-event namespace: the turn's first
    human-authored prompt is ``<turn_id>:user`` (later ones in the same turn,
    e.g. accepted corrections, ``<turn_id>:user:<n>``); assistant and tool rows
    are ``<turn_id>:assistant``, the message every live event of the turn
    updates; anything else (markers, scaffolding) gets a row-specific id.
    The turn's first prompt also gets ``client_message_id`` (the id the client
    sent with ``prompt.submit``). Every labelled row gets ``seq``'s
    ``session_seq`` / ``seq_epoch`` / ``seq_session_id``: the live event
    watermark at labelling time, so a client knows every frame of this turn
    numbered at or below it is already reflected in the row.

    Rows that already carry a ``turn_id`` are left alone, as are compression
    summaries and rows older than ``min_timestamp`` (compaction re-inserts
    carried-forward rows with their original timestamps). Returns the number
    of rows labelled.
    """
    ids = [sid for sid in dict.fromkeys(session_ids) if sid]
    if not ids or not turn_id:
        return 0
    seq_fields = _seq_fields(seq)

    def _do(conn: sqlite3.Connection) -> int:
        labelled = 0
        for row_id, meta, identity in _turn_row_labels(
            db, conn, ids, turn_id, after_id, min_timestamp, client_message_id
        ):
            if meta.get("turn_id"):
                continue
            meta.update(identity)
            meta.update(seq_fields)
            conn.execute(
                "UPDATE messages SET display_metadata = ? WHERE id = ?",
                (json.dumps(meta), row_id),
            )
            labelled += 1
        return labelled

    return int(_holder(db)._execute_write(_do) or 0)


def http_status_from_error(error: str) -> Optional[int]:
    """The upstream HTTP status named in an error text (4xx/5xx), if any."""
    match = _HTTP_STATUS_RE.search(error or "")
    return int(match.group(1)) if match else None


def classify_error_type(error: str, error_surface: Optional[dict]) -> str:
    code = str((error_surface or {}).get("code") or "").strip()
    if code and code != "unknown":
        return code
    status = http_status_from_error(error)
    if status is not None:
        return _HTTP_STATUS_TYPES.get(status, f"http_{status}")
    lowered = (error or "").lower()
    for fragment, error_type in _TEXT_ERROR_TYPES:
        if fragment in lowered:
            return error_type
    return code or "unknown"


def record_turn_failure(
    db: Any,
    *,
    session_id: str,
    turn_id: str,
    error: str,
    error_surface: Optional[dict] = None,
    partial_text: str = "",
    user_text: str = "",
    display_text: str = "",
    client_message_id: Optional[str] = None,
    seq: Optional[dict[str, Any]] = None,
    timestamp: Optional[float] = None,
) -> Optional[int]:
    """Store one failed turn (idempotent per session+turn).

    Returns the record id, or None when nothing was written (unknown session,
    duplicate, or the store refused the write).
    """
    if not session_id or not turn_id:
        return None
    surface = dict(error_surface) if isinstance(error_surface, dict) else {}
    error_text = str(error or "") or "turn failed"
    error_type = classify_error_type(error_text, surface)
    http_status = http_status_from_error(error_text)
    layer = str(surface.get("layer") or "") or None
    retryable = surface.get("retryable")
    retryable_value = int(retryable) if isinstance(retryable, bool) else None
    message_id = assistant_message_id(turn_id)
    when = float(timestamp) if timestamp is not None else time.time()
    seq_fields = _seq_fields(seq)

    def _do(conn: sqlite3.Connection) -> Optional[int]:
        if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
            # Lazy session that never persisted a row: nothing to attach to.
            return None
        after = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]
        cursor = conn.execute(
            "INSERT OR IGNORE INTO turn_failures (session_id, turn_id, message_id, "
            "status, error_type, error_layer, retryable, http_status, error, "
            "display_text, partial_text, user_text, client_message_id, "
            "after_message_id, session_seq, seq_epoch, seq_session_id, "
            "error_surface, timestamp) "
            "VALUES (?, ?, ?, 'error', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                turn_id,
                message_id,
                error_type,
                layer,
                retryable_value,
                http_status,
                error_text,
                display_text or None,
                partial_text or None,
                user_text or None,
                client_message_id or None,
                int(after or 0),
                seq_fields.get("session_seq"),
                seq_fields.get("seq_epoch"),
                seq_fields.get("seq_session_id"),
                json.dumps(surface) if surface else None,
                when,
            ),
        )
        return int(cursor.lastrowid) if cursor.rowcount else None

    return _holder(db)._execute_write(_do)


def _col(row: Any, key: str) -> Any:
    """A column of a turn_failures row, None when the column does not exist."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _failure_row_to_message(row: Any) -> dict[str, Any]:
    surface = _decode_meta(row["error_surface"]) or {}
    retryable = row["retryable"]
    error = row["error"] or ""
    message: dict[str, Any] = {
        # Negative so it can never collide with (or be mistaken for) a
        # messages row id; clients that require a numeric id still parse it.
        "id": -int(row["id"]),
        "role": "assistant",
        "content": row["partial_text"] or "",
        "status": row["status"] or "error",
        "error": error,
        # The copy the live terminal frame showed for this failure.
        "display_text": _col(row, "display_text") or (f"Error: {error}" if error else "Error"),
        "error_type": row["error_type"] or "unknown",
        "retryable": None if retryable is None else bool(retryable),
        "turn_id": row["turn_id"],
        "message_id": row["message_id"],
        "client_message_id": _col(row, "client_message_id"),
        "session_seq": _col(row, "session_seq"),
        "seq_epoch": _col(row, "seq_epoch"),
        "seq_session_id": _col(row, "seq_session_id"),
        "display_kind": TURN_ERROR_DISPLAY_KIND,
        "timestamp": row["timestamp"],
        "session_id": row["session_id"],
        "turn_failure_id": row["id"],
        "after_message_id": row["after_message_id"],
    }
    if row["error_layer"]:
        message["error_layer"] = row["error_layer"]
    if _col(row, "http_status"):
        message["http_status"] = row["http_status"]
    if surface:
        message["error_surface"] = surface
    if row["user_text"]:
        message["user_text"] = row["user_text"]
    return message


def get_turn_failures(db: Any, session_ids: Iterable[str]) -> list[dict[str, Any]]:
    """Failed-turn records of ``session_ids`` as history messages, oldest first."""
    ids = [sid for sid in dict.fromkeys(session_ids) if sid]
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    try:
        with _holder(db)._read_ctx() as conn:
            rows = conn.execute(
                f"SELECT * FROM turn_failures WHERE session_id IN ({placeholders}) "
                "ORDER BY after_message_id, id",
                tuple(ids),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        # A store an older runtime created and no writer has opened since
        # (read-only handles skip schema init): no table, no failures yet.
        logger.debug("turn_failures unavailable: %s", exc)
        return []
    except (AttributeError, TypeError):  # TypeError: no SQLite holder (non-SQLite backend)
        return []
    return [_failure_row_to_message(row) for row in rows]


def promote_turn_identity(message: dict[str, Any]) -> dict[str, Any]:
    """Give a history row every :data:`ROW_IDENTITY_KEYS` key at the top level.

    Values come from ``display_metadata`` (written by :func:`tag_turn_messages`);
    a row written before CN P-100, or by a non-gateway platform, gets None.
    Keys the row already has at the top level are kept as they are.
    """
    meta = message.get("display_metadata")
    if not isinstance(meta, dict):
        meta = _decode_meta(meta) or {}
    for key in ROW_IDENTITY_KEYS:
        if key in message:
            continue
        value = meta.get(key)
        message[key] = value if value not in ("", None) else None
    return message


def identity_by_row_id(db: Any, row_ids: Iterable[Any]) -> dict[int, dict[str, Any]]:
    """Persisted turn identity of ``row_ids``: ``{row_id: {key: value}}``.

    For readers whose rows come from memory rather than the store (RPC
    ``session.history``); rows without a label are left out.
    """
    ids = sorted({int(r) for r in row_ids if isinstance(r, int) and r > 0})
    found: dict[int, dict[str, Any]] = {}
    try:
        with _holder(db)._read_ctx() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT id, display_metadata FROM messages WHERE id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    meta = _decode_meta(row["display_metadata"]) or {}
                    picked = {k: meta[k] for k in ROW_IDENTITY_KEYS if meta.get(k) not in (None, "")}
                    if picked:
                        found[int(row["id"])] = picked
    except (sqlite3.Error, AttributeError, TypeError):  # TypeError: no SQLite holder
        logger.debug("turn identity lookup skipped", exc_info=True)
    return found


def open_turn_identities(
    db: Any, session_ids: Iterable[str], open_turn: Optional[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """CN fork (P-153): identity of the rows a still-running turn has written so far.

    Rows get their stored label only when the turn ends, so a history read in
    the middle of a turn used to return its rows without a ``turn_id`` and the
    client had to guess which live reply they belong to. ``open_turn`` is
    ``tui_gateway.session_history.open_turn_for``'s answer. Read-only: nothing
    is written, and the ids are the ones the end of the turn will store.
    ``turn_open`` tells the client the rows are not the whole turn yet.
    """
    if not open_turn:
        return {}
    ids = [sid for sid in dict.fromkeys([*open_turn["session_ids"], *session_ids]) if sid]
    try:
        with _holder(db)._read_ctx() as conn:
            labels = _turn_row_labels(
                db, conn, ids, open_turn["turn_id"], open_turn["after_id"],
                open_turn.get("min_timestamp"), open_turn.get("client_message_id"))
    except (sqlite3.Error, AttributeError, TypeError):  # TypeError: no SQLite holder
        logger.debug("open turn identity skipped", exc_info=True)
        return {}
    return {row_id: {**identity, "turn_open": True} for row_id, _meta, identity in labels}


def merge_turn_failures(
    messages: list[dict[str, Any]],
    failures: list[dict[str, Any]],
    *,
    id_key: str = "id",
    text_key: Optional[str] = None,
    include_before_first: bool = True,
    include_after_last: bool = True,
) -> list[dict[str, Any]]:
    """Insert failure messages after the row each one is anchored to.

    For a page of history, failures anchored inside the page's id range are
    always included; those anchored before its first row only when the page
    is the oldest (``include_before_first``), and after its last row only
    when it is the newest (``include_after_last``). ``text_key`` copies the
    failure text into the key a projection uses for content (``text`` for
    ``session.history``).
    """
    if not failures:
        return messages
    ids = [m.get(id_key) for m in messages if isinstance(m.get(id_key), int)]
    if ids:
        first, last = min(ids), max(ids)
    else:
        first, last = None, None

    def _wanted(anchor: int) -> bool:
        if first is None:
            return include_before_first or include_after_last
        if first <= anchor <= last:
            return True
        if anchor < first:
            return include_before_first
        return include_after_last

    picked = []
    for failure in failures:
        anchor = int(failure.get("after_message_id") or 0)
        if _wanted(anchor):
            item = dict(failure)
            if text_key and text_key not in item:
                item[text_key] = item.get("content") or ""
            picked.append((anchor, int(item.get("turn_failure_id") or 0), item))
    if not picked:
        return messages
    picked.sort(key=lambda entry: (entry[0], entry[1]))

    merged: list[dict[str, Any]] = []
    pending = 0
    for message in messages:
        row_id = message.get(id_key)
        if isinstance(row_id, int):
            while pending < len(picked) and picked[pending][0] < row_id:
                merged.append(picked[pending][2])
                pending += 1
        merged.append(message)
    merged.extend(item for _, _, item in picked[pending:])
    return merged
