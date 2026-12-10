"""Core #181: the bundled-SQLite release check and the frozen-runtime hint."""
import runpy
import sys
from pathlib import Path

import pytest

import sqlite_support  # [CN-fork] P-080: the hint moved out of hermes_state in v0.23.6

SMOKE = Path(__file__).resolve().parents[1] / "scripts" / "smoke_runtime_sqlite.py"


def test_frozen_runtime_hint_does_not_suggest_hermes_update(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    hint = sqlite_support.wal_reset_repair_hint()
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


def _load_pin_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "pin_windows_sqlite.py"
    return runpy.run_path(str(path), run_name="pin_windows_sqlite")


def test_windows_pin_rejects_tampered_archive():
    pin = _load_pin_script()
    with pytest.raises(SystemExit, match="size"):
        pin["verify_archive"](b"not the sqlite archive")
    with pytest.raises(SystemExit, match="SHA3-256"):
        pin["verify_archive"](b"x" * pin["SQLITE_SIZE"])


def test_windows_pin_refuses_interpreters_without_a_sqlite_dll(tmp_path):
    pin = _load_pin_script()
    with pytest.raises(SystemExit, match="does not load SQLite from a DLL"):
        pin["main"](["--dll-dir", str(tmp_path)])


def test_release_workflow_pins_sqlite_on_every_platform():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release-runtime.yml").read_text()
    assert "scripts/build_linux_sqlite.sh" in workflow
    assert "python scripts/pin_windows_sqlite.py" in workflow
    assert "matrix.platform == 'win32'" in workflow
    # Every platform builds with the standalone interpreter pm/lock.json pins, whose
    # SQLite is fixed; setup-python's macOS CPython links 3.50.4 statically.
    # [CN-fork] D-0039: v0.23.6 takes it from setup-pm (CPython 3.15.2 python-build-standalone)
    # instead of ``uv python find --managed-python 3.14.7``.
    assert "uses: ./.github/actions/setup-pm" in workflow
    assert 'build_python="$HERMES_PYTHON"' in workflow
    # setup-python only bootstraps setup-pm on runners whose python3 is older than 3.11.
    assert workflow.count("uses: actions/setup-python@") == 1
    assert workflow.index("uses: actions/setup-python@") < workflow.index("uses: ./.github/actions/setup-pm")
    assert "scripts/smoke_runtime_sqlite.py" in workflow
