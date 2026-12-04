"""A check that keeps failing is reported at WARNING once, not every probe."""

import logging

import pytest

import tools.registry as registry


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    registry.invalidate_check_fn_cache()
    # Re-probe on every call, like a long session crossing many TTL windows.
    monkeypatch.setattr(registry, "_CHECK_FN_TTL_SECONDS", 0)
    monkeypatch.setattr(registry, "_CHECK_FN_FAILURE_GRACE_SECONDS", 0)
    monkeypatch.setattr(registry, "check_fn_cache_scope", lambda: None)
    yield
    registry.invalidate_check_fn_cache()


def _warnings(caplog):
    return [r for r in caplog.records
            if r.levelno >= logging.WARNING and "check_fn" in r.getMessage()]


def test_repeated_failure_warns_once(caplog):
    def check_browser_requirements():
        return False

    caplog.set_level(logging.DEBUG, logger="tools.registry")
    for _ in range(5):
        assert registry._check_fn_cached(check_browser_requirements) is False
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "check_browser_requirements returned False" in warnings[0].getMessage()
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG and "(unchanged)" in r.getMessage()]
    assert len(debug) == 4


def test_failure_after_recovery_warns_again(caplog):
    state = {"ok": False}

    def check_sandbox_requirements():
        return state["ok"]

    caplog.set_level(logging.WARNING, logger="tools.registry")
    registry._check_fn_cached(check_sandbox_requirements)
    state["ok"] = True
    assert registry._check_fn_cached(check_sandbox_requirements) is True
    state["ok"] = False
    registry._check_fn_cached(check_sandbox_requirements)
    assert len(_warnings(caplog)) == 2


def test_invalidate_resets_reporting(caplog):
    def check_computer_use_requirements():
        return False

    caplog.set_level(logging.WARNING, logger="tools.registry")
    registry._check_fn_cached(check_computer_use_requirements)
    registry.invalidate_check_fn_cache()
    registry._check_fn_cached(check_computer_use_requirements)
    assert len(_warnings(caplog)) == 2
