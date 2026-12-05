"""CN-fork P-094: unavailable check_fn results stay out of errors.log.

A check_fn returning False is ordinary configuration (feature off, no
credential), so it must not log at WARNING on every turn. get_definitions()
instead writes one INFO summary per session, repeated only when a new check
starts failing for that session.
"""

import json
import logging

import pytest

from tools import registry as registry_mod
from tools.registry import ToolRegistry, invalidate_check_fn_cache


def _handler(args, **kwargs):
    return json.dumps({"ok": True})


def _schema(name):
    return {"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}


def _off_one():
    return False


def _off_two():
    return False


def _boom():
    raise RuntimeError("probe exploded")


@pytest.fixture
def reg(monkeypatch):
    invalidate_check_fn_cache()
    session = {"id": "sess-a"}
    monkeypatch.setattr(registry_mod, "_unavailable_report_key", lambda: session["id"])
    r = ToolRegistry()
    r.register(name="free", toolset="free", schema=_schema("free"), handler=_handler)
    r.register(name="one", toolset="one", schema=_schema("one"), handler=_handler, check_fn=_off_one)
    r.register(name="two", toolset="two", schema=_schema("two"), handler=_handler, check_fn=_off_two)
    r.register(name="boom", toolset="boom", schema=_schema("boom"), handler=_handler, check_fn=_boom)
    r._test_session = session
    yield r
    invalidate_check_fn_cache()


def _summaries(caplog):
    return [
        rec for rec in caplog.records
        if rec.name == "tools.registry" and "availability check(s) unavailable" in rec.getMessage()
    ]


def test_unavailable_checks_never_warn(reg, caplog):
    with caplog.at_level(logging.DEBUG, logger="tools.registry"):
        for _ in range(3):
            invalidate_check_fn_cache()  # force a re-probe, like an expired TTL
            defs = reg.get_definitions({"free", "one", "two", "boom"})
            assert [d["function"]["name"] for d in defs] == ["free"]
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == []
    # The per-check detail is still there for anyone running at DEBUG.
    debug = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)
    assert "_off_one returned False" in debug
    assert "_boom raised" in debug


def test_one_summary_per_session(reg, caplog):
    with caplog.at_level(logging.INFO, logger="tools.registry"):
        reg.get_definitions({"one", "two", "boom"})
        reg.get_definitions({"one", "two", "boom"})
        reg.get_definitions({"one"})
    lines = _summaries(caplog)
    assert len(lines) == 1
    msg = lines[0].getMessage()
    assert lines[0].levelno == logging.INFO
    assert "for session sess-a" in msg
    assert "_off_one" in msg and "_off_two" in msg and "_boom" in msg

    caplog.clear()
    reg._test_session["id"] = "sess-b"
    with caplog.at_level(logging.INFO, logger="tools.registry"):
        reg.get_definitions({"one", "two"})
        reg.get_definitions({"one", "two"})
    assert len(_summaries(caplog)) == 1


def test_newly_failing_check_is_reported_once(reg, caplog):
    with caplog.at_level(logging.INFO, logger="tools.registry"):
        reg.get_definitions({"one"})
        reg.get_definitions({"one", "two"})
        reg.get_definitions({"one", "two"})
    lines = [r.getMessage() for r in _summaries(caplog)]
    assert len(lines) == 2
    assert "_off_one" in lines[0]
    assert "1 tool availability check(s)" in lines[1] and "_off_two" in lines[1]
    assert "_off_one" not in lines[1]


def test_all_available_logs_nothing(caplog):
    invalidate_check_fn_cache()
    r = ToolRegistry()
    r.register(name="ok", toolset="ok", schema=_schema("ok"), handler=_handler, check_fn=lambda: True)
    with caplog.at_level(logging.DEBUG, logger="tools.registry"):
        assert len(r.get_definitions({"ok"})) == 1
    assert _summaries(caplog) == []


def test_report_memory_is_bounded(monkeypatch):
    invalidate_check_fn_cache()
    monkeypatch.setattr(registry_mod, "_UNAVAILABLE_REPORT_MAX_SESSIONS", 3)
    for i in range(10):
        monkeypatch.setattr(registry_mod, "_unavailable_report_key", lambda i=i: f"s{i}")
        registry_mod._report_unavailable_checks(["x"])
    assert list(registry_mod._unavailable_reported) == ["s7", "s8", "s9"]
    invalidate_check_fn_cache()
    assert len(registry_mod._unavailable_reported) == 0


def test_recovered_check_is_summarized_again(monkeypatch, caplog):
    invalidate_check_fn_cache()
    monkeypatch.setattr(registry_mod, "_CHECK_FN_TTL_SECONDS", 0)
    monkeypatch.setattr(registry_mod, "_CHECK_FN_FAILURE_GRACE_SECONDS", 0)
    monkeypatch.setattr(registry_mod, "check_fn_cache_scope", lambda: None)
    monkeypatch.setattr(registry_mod, "_unavailable_report_key", lambda: "sess-r")
    state = {"ok": False}

    def _flaky():
        return state["ok"]

    r = ToolRegistry()
    r.register(name="flaky", toolset="flaky", schema=_schema("flaky"), handler=_handler, check_fn=_flaky)
    with caplog.at_level(logging.INFO, logger="tools.registry"):
        r.get_definitions({"flaky"})
        r.get_definitions({"flaky"})
        state["ok"] = True
        assert len(r.get_definitions({"flaky"})) == 1
        state["ok"] = False
        r.get_definitions({"flaky"})
    assert len(_summaries(caplog)) == 2
    invalidate_check_fn_cache()
