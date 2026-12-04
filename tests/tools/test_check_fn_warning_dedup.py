"""A check that keeps failing stays out of errors.log (P-090, P-094).

P-090 reported the first failure of each check at WARNING and repeats at
DEBUG. P-094 moves the per-check line to DEBUG altogether (the per-session
INFO summary lives in get_definitions(); see test_registry_unavailable_log.py)
but keeps P-090's "first time / unchanged" bookkeeping for the detail line.
"""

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


def _first_reports(caplog):
    return [r for r in caplog.records
            if "check_fn" in r.getMessage() and "until it passes" in r.getMessage()]


def test_repeated_failure_never_warns(caplog):
    def check_browser_requirements():
        return False

    caplog.set_level(logging.DEBUG, logger="tools.registry")
    for _ in range(5):
        assert registry._check_fn_cached(check_browser_requirements) is False
    assert _warnings(caplog) == []
    first = _first_reports(caplog)
    assert len(first) == 1
    assert first[0].levelno == logging.DEBUG
    assert "check_browser_requirements returned False" in first[0].getMessage()
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG and "(unchanged)" in r.getMessage()]
    assert len(debug) == 4


def test_failure_after_recovery_is_reported_again(caplog):
    state = {"ok": False}

    def check_sandbox_requirements():
        return state["ok"]

    caplog.set_level(logging.DEBUG, logger="tools.registry")
    registry._check_fn_cached(check_sandbox_requirements)
    state["ok"] = True
    assert registry._check_fn_cached(check_sandbox_requirements) is True
    state["ok"] = False
    registry._check_fn_cached(check_sandbox_requirements)
    assert len(_first_reports(caplog)) == 2
    assert _warnings(caplog) == []


def test_invalidate_resets_reporting(caplog):
    def check_computer_use_requirements():
        return False

    caplog.set_level(logging.DEBUG, logger="tools.registry")
    registry._check_fn_cached(check_computer_use_requirements)
    registry.invalidate_check_fn_cache()
    registry._check_fn_cached(check_computer_use_requirements)
    assert len(_first_reports(caplog)) == 2
    assert _warnings(caplog) == []
