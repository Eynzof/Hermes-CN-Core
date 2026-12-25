"""Lineage-aware session usage queries (main loop, aux tasks, delegated descendants).

Reads ``state.db`` without altering its schema: works over a ``StoreHolder``,
a ``persistence`` store handle, a ``hermes_state.SessionDB``, a ``Path``, or a
``sqlite3.Connection``.
"""
from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Any, Iterator

from hermes_cli.sqlite_safe_read import connect_tracked

_USAGE_SUM_COLS = """
    COALESCE(SUM(api_call_count), 0) AS api_calls,
    COALESCE(SUM(input_tokens), 0) AS input_tokens,
    COALESCE(SUM(output_tokens), 0) AS output_tokens,
    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
    COALESCE(SUM(CASE WHEN actual_cost_usd IS NOT NULL AND actual_cost_usd > 0
                      THEN actual_cost_usd ELSE COALESCE(estimated_cost_usd, 0) END), 0) AS cost_usd
"""
_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "api_calls", "cost_usd",
)


def empty_usage() -> dict[str, Any]:
    return {field: 0 for field in _USAGE_FIELDS} | {"cost_usd": 0.0}


def usage_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return empty_usage()
    data = dict(row) if not isinstance(row, dict) else row
    out: dict[str, Any] = {}
    for field in _USAGE_FIELDS:
        value = data.get(field, 0) or 0
        out[field] = float(value) if field == "cost_usd" else int(value)
    return out


class _ConnReader:
    """Thin adapter exposing ``_read_one`` / ``_read_all`` on a plain sqlite3.Connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _read_one(self, sql: str, params: Any = ()) -> Any:
        return self._conn.execute(sql, params).fetchone()

    def _read_all(self, sql: str, params: Any = ()) -> list[Any]:
        return self._conn.execute(sql, params).fetchall()


def _resolve_holder(source: Any) -> Any:
    if hasattr(source, "_read_all") and hasattr(source, "_read_one"):
        return source
    holder_fn = getattr(source, "holder", None)
    if callable(holder_fn):
        return holder_fn()
    store = getattr(source, "_store", None)
    if store is not None:
        inner_holder = getattr(store, "holder", None)
        if callable(inner_holder):
            return inner_holder()
    return None


def has_usage_source(source: Any) -> bool:
    """True when *source* can back SQLite lineage queries (holder, db_path, scope, or connection)."""
    if source is None:
        return False
    if isinstance(source, (sqlite3.Connection, str, Path)):
        return True
    if _resolve_holder(source) is not None or getattr(source, "db_path", None):
        return True
    scope = getattr(source, "scope", None)
    return scope is not None and getattr(scope, "profile_dir", None) is not None


@contextlib.contextmanager
def _open_reader(source: Any) -> Iterator[Any]:
    if isinstance(source, sqlite3.Connection):
        source.row_factory = sqlite3.Row
        yield _ConnReader(source)
        return
    holder = _resolve_holder(source)
    if holder is not None:
        yield holder
        return
    from agent.runtime_session_store import is_worker_process  # health: allow PLC0415 -- leaf worker guard

    if is_worker_process():
        yield None
        return
    db_path: Path | None = None
    if isinstance(source, (str, Path)):
        db_path = Path(source)
    elif getattr(source, "db_path", None):
        db_path = Path(source.db_path)
    elif getattr(source, "scope", None) is not None:
        profile_dir = getattr(source.scope, "profile_dir", None)
        if profile_dir is not None:
            db_path = Path(profile_dir) / "state.db"
    if db_path is None or not db_path.exists():
        yield None
        return
    conn = connect_tracked(f"{db_path.as_uri()}?mode=ro", tracking_path=db_path, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        yield _ConnReader(conn)
    finally:
        conn.close()


def session_lineage_ids(source: Any, session_id: str) -> list[str]:
    """The session plus all descendant session ids (breadth-first, cycle-safe, depth cap 10)."""
    if not session_id:
        return []
    with _open_reader(source) as reader:
        if reader is None:
            return [session_id]
        rows = reader._read_all(
            """
            WITH RECURSIVE lineage(id, depth) AS (
                SELECT id, 0 FROM sessions WHERE id = ?
                UNION
                SELECT s.id, l.depth + 1
                  FROM sessions s JOIN lineage l ON s.parent_session_id = l.id
                 WHERE l.depth < 10
            )
            SELECT id FROM lineage ORDER BY depth, id
            """,
            [session_id],
        )
    ids = [row["id"] for row in rows] if rows else []
    if not ids:
        return [session_id]
    if session_id not in ids:
        ids.insert(0, session_id)
    return ids


def _read_main_usage(reader: Any, session_id: str) -> dict[str, Any]:
    main_row = reader._read_one(
        f"SELECT {_USAGE_SUM_COLS} FROM session_model_usage WHERE session_id = ? AND task = ''",
        [session_id],
    )
    main = usage_dict(main_row)
    if main["api_calls"] == 0 and not any(main[k] for k in _USAGE_FIELDS if k != "cost_usd"):
        legacy = reader._read_one(
            """SELECT COALESCE(api_call_count, 0) AS api_calls,
                      COALESCE(input_tokens, 0) AS input_tokens,
                      COALESCE(output_tokens, 0) AS output_tokens,
                      COALESCE(cache_read_tokens, 0) AS cache_read_tokens,
                      COALESCE(cache_write_tokens, 0) AS cache_write_tokens,
                      COALESCE(reasoning_tokens, 0) AS reasoning_tokens,
                      COALESCE(CASE WHEN actual_cost_usd IS NOT NULL AND actual_cost_usd > 0
                                    THEN actual_cost_usd ELSE COALESCE(estimated_cost_usd, 0) END, 0) AS cost_usd
                 FROM sessions WHERE id = ?""",
            [session_id],
        )
        main = usage_dict(legacy)
    return main


def _read_children_usage(reader: Any, child_ids: list[str]) -> dict[str, dict[str, Any]]:
    children: dict[str, dict[str, Any]] = {}
    if not child_ids:
        return children
    marks = ",".join("?" * len(child_ids))
    child_rows = reader._read_all(
        f"SELECT session_id, {_USAGE_SUM_COLS} FROM session_model_usage "
        f"WHERE session_id IN ({marks}) GROUP BY session_id",
        child_ids,
    )
    for row in child_rows:
        data = dict(row)
        cid = data.pop("session_id")
        children[cid] = usage_dict(data)
    missing = [cid for cid in child_ids if cid not in children]
    if missing:
        m_marks = ",".join("?" * len(missing))
        legacy_rows = reader._read_all(
            f"""SELECT id AS session_id,
                       COALESCE(api_call_count, 0) AS api_calls,
                       COALESCE(input_tokens, 0) AS input_tokens,
                       COALESCE(output_tokens, 0) AS output_tokens,
                       COALESCE(cache_read_tokens, 0) AS cache_read_tokens,
                       COALESCE(cache_write_tokens, 0) AS cache_write_tokens,
                       COALESCE(reasoning_tokens, 0) AS reasoning_tokens,
                       COALESCE(CASE WHEN actual_cost_usd IS NOT NULL AND actual_cost_usd > 0
                                     THEN actual_cost_usd ELSE COALESCE(estimated_cost_usd, 0) END, 0) AS cost_usd
                  FROM sessions WHERE id IN ({m_marks})""",
            missing,
        )
        for row in legacy_rows:
            data = dict(row)
            cid = data.pop("session_id")
            parsed = usage_dict(data)
            if parsed["api_calls"] or any(parsed[k] for k in _USAGE_FIELDS if k != "cost_usd"):
                children[cid] = parsed
    return children


def session_usage_breakdown(
    source: Any, session_id: str, *, include_children: bool = True,
) -> dict[str, Any]:
    """Lineage-aware usage split: own main, own aux by task, each child's total, and grand total."""
    if not session_id:
        return {"main": empty_usage(), "aux": {}, "children": {}, "total": empty_usage()}
    with _open_reader(source) as reader:
        if reader is None:
            return {"main": empty_usage(), "aux": {}, "children": {}, "total": empty_usage()}
        main = _read_main_usage(reader, session_id)
        aux_rows = reader._read_all(
            f"SELECT task, {_USAGE_SUM_COLS} FROM session_model_usage "
            "WHERE session_id = ? AND task != '' GROUP BY task ORDER BY task",
            [session_id],
        )
        aux: dict[str, dict[str, Any]] = {}
        for row in aux_rows:
            data = dict(row)
            aux[str(data.pop("task"))] = usage_dict(data)
        children: dict[str, dict[str, Any]] = {}
        if include_children:
            lineage = session_lineage_ids(reader, session_id)
            child_ids = [sid for sid in lineage if sid != session_id]
            children = _read_children_usage(reader, child_ids)
    total = empty_usage()
    for bucket in (main, *aux.values(), *children.values()):
        for field in _USAGE_FIELDS:
            total[field] += bucket.get(field, 0)
    total["cost_usd"] = round(float(total["cost_usd"]), 8)
    return {"main": main, "aux": aux, "children": children, "total": total}


def session_lineage_usage(source: Any, session_id: str) -> dict[str, Any]:
    """Public thin wrapper over :func:`session_usage_breakdown` (lineage total included)."""
    return session_usage_breakdown(source, session_id, include_children=True)


def root_session_ids(source: Any, session_ids: list[str]) -> list[str]:
    """Filter *session_ids* down to root sessions (``parent_session_id IS NULL``), preserving order."""
    if not session_ids:
        return []
    with _open_reader(source) as reader:
        if reader is None:
            return list(session_ids)
        marks = ",".join("?" * len(session_ids))
        rows = reader._read_all(
            f"SELECT id FROM sessions WHERE id IN ({marks}) AND parent_session_id IS NULL",
            session_ids,
        )
    found = {row["id"] for row in rows} if rows else set()
    return [sid for sid in session_ids if sid in found] if found else list(session_ids)


def count_lineage_user_turns(source: Any, lineage: list[str]) -> int:
    """Count active user-role rows across *lineage* in ``state.db``."""
    if not lineage:
        return 0
    try:
        with _open_reader(source) as reader:
            if reader is None:
                return 0
            marks = ",".join("?" * len(lineage))
            row = reader._read_one(
                f"SELECT COUNT(*) FROM messages WHERE session_id IN ({marks}) "
                "AND role = 'user' AND COALESCE(active, 1) = 1",
                lineage,
            )
            return int((row[0] if row else 0) or 0)
    except Exception:  # health: allow BLE001 -- turn count is advisory; unreadable db yields 0
        return 0


__all__ = [
    "count_lineage_user_turns",
    "empty_usage",
    "root_session_ids",
    "session_lineage_ids",
    "session_lineage_usage",
    "session_usage_breakdown",
    "usage_dict",
]
