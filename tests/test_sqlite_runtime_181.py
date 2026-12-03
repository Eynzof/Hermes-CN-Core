"""Core #181: the bundled-SQLite release check and the frozen-runtime hint."""
import runpy
import sys
from pathlib import Path

import pytest

import hermes_state

SMOKE = Path(__file__).resolve().parents[1] / "scripts" / "smoke_runtime_sqlite.py"


def test_frozen_runtime_hint_does_not_suggest_hermes_update(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    hint = hermes_state._wal_reset_repair_hint()
    assert "hermes update" not in hint
    assert "Desktop" in hint


def test_smoke_rejects_vulnerable_sqlite(monkeypatch, capsys):
    import sqlite3

    monkeypatch.setattr(sqlite3, "sqlite_version", "3.50.4")
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 50, 4))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SMOKE), run_name="__main__")
    assert exc.value.code == 1
    assert "WAL-reset" in capsys.readouterr().out


def test_smoke_accepts_backport_release(monkeypatch, capsys):
    import sqlite3

    # Compile options and FTS/RTREE probes still run against the real library.
    if sqlite3.sqlite_version_info < (3, 34, 0):
        pytest.skip("host SQLite too old for the trigram probe")
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.50.7")
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 50, 7))
    runpy.run_path(str(SMOKE), run_name="__main__")
    assert "OK" in capsys.readouterr().out
