"""Regression for #139: a relocated gateway runtime (``HERMES_GATEWAY_RUNTIME_DIR``)
keeps its token locks beside the runtime instead of in ``$XDG_STATE_HOME``."""

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_lock_env(monkeypatch):
    # tests/conftest.py sets HERMES_GATEWAY_LOCK_DIR process-wide.
    for name in ("HERMES_GATEWAY_LOCK_DIR", "HERMES_GATEWAY_RUNTIME_DIR", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_runtime_dir_only_moves_the_token_locks(_clean_lock_env, tmp_path):
    from gateway import status

    runtime = tmp_path / "rt"
    _clean_lock_env.setenv("HERMES_GATEWAY_RUNTIME_DIR", str(runtime))
    assert status._get_lock_dir() == runtime / "token-locks"


def test_lock_dir_override_wins_over_runtime_dir(_clean_lock_env, tmp_path):
    from gateway import status

    _clean_lock_env.setenv("HERMES_GATEWAY_RUNTIME_DIR", str(tmp_path / "rt"))
    _clean_lock_env.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    assert status._get_lock_dir() == tmp_path / "locks"


def test_neither_set_keeps_the_xdg_default(_clean_lock_env, tmp_path):
    from gateway import status

    _clean_lock_env.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    assert status._get_lock_dir() == tmp_path / "xdg-state" / "hermes" / "gateway-locks"


def test_update_recovery_agrees_with_the_gateway_resolver(_clean_lock_env, tmp_path):
    from gateway import status
    from hermes_cli import update_restart_recovery as recovery

    _clean_lock_env.setenv("HERMES_GATEWAY_RUNTIME_DIR", str(tmp_path / "rt"))
    assert os.path.normpath(recovery._host_state_dir()) == os.path.normpath(
        str(status._get_lock_dir())
    )