"""Regression for #262: a slow-disk browse reconcile answers the actionable
"too slow / nothing was changed" 503, not the generic "schema unavailable or
corrupt" one.

A store that lags ``SCHEMA_SQL`` is caught up additively on the read-only browse
path under a time budget. When the disk is too slow to finish in budget the
browse refuses with the actionable message; a ``sqlite3.OperationalError``
escaping the reconciler (``database is locked`` from ``BEGIN IMMEDIATE``, or
``interrupted`` raised before the budget flag was set) used to fold into the
generic ``_SCHEMA_UNAVAILABLE`` 503.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from fastapi import HTTPException

from hermes_cli.web_server_sessions import _open_session_db_at_path
from hermes_state import SessionDB

_ADDED_TABLES = ("runtime_epoch", "session_admissions", "worker_executions", "worker_receipts")
_ADDED_COLUMNS = (("sessions", "runtime_revision"), ("sessions", "runtime_generation"),
                  ("async_delegations", "owner_execution_id"))


def _pre_merge_store(path, *, version=31):
    """The shape a store kept by the release before #106742 has."""
    with SessionDB(db_path=path) as db:
        db.create_session("kept", source="cli")
        db.append_message("kept", role="user", content="history survives")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER IF EXISTS sessions_runtime_ledger_delete_guard")
        for table in reversed(_ADDED_TABLES):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("DROP INDEX IF EXISTS idx_sessions_local_created_started")
        for table, column in _ADDED_COLUMNS:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("UPDATE schema_version SET version = ?", (version,))
        conn.commit()
    return path


def _profile_home(tmp_path, name="scribe"):
    home = tmp_path / "profiles" / name
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    return home


@pytest.mark.parametrize(
    "err",
    [sqlite3.OperationalError("database is locked"), sqlite3.OperationalError("interrupted")],
)
def test_reconcile_operational_error_answers_the_actionable_503(tmp_path, monkeypatch, err):
    import hermes_state_reconcile

    path = _pre_merge_store(_profile_home(tmp_path) / "state.db")

    def boom(target, budget):
        raise err

    monkeypatch.setattr(hermes_state_reconcile, "_apply_additive_schema", boom)

    with pytest.raises(HTTPException) as excinfo:
        _open_session_db_at_path(path, read_only=True)

    assert excinfo.value.status_code == 503
    detail = str(excinfo.value.detail)
    assert "nothing was changed" in detail
    assert "sessions repair" in detail
    assert "unavailable or corrupt" not in detail