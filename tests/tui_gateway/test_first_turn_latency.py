"""P-095: the first send of a new Desktop session must not wait on the agent
build or re-apply an unchanged model.

Measured on cn.25: Desktop confirms the session model with ``config.set
model`` right before the first ``prompt.submit``. That call waited for the
whole cold agent build and then re-applied the same model (client rebuild,
two context-window probes, system-prompt rebuild): ~0.9 s on a Mac Studio and
~2 s on Windows, all on the send path.
"""
from __future__ import annotations

import threading
import types

import pytest

from agent.command_token_source import CommandTokenSource
from tui_gateway import server

MODEL = "qwen3.8-flash"
PROVIDER = "custom:strata"
BASE = "http://192.168.50.2:18080/v1"


def _result(**over):
    data = dict(
        success=True,
        new_model=MODEL,
        target_provider=PROVIDER,
        base_url=BASE,
        api_key="k",
        api_mode="chat_completions",
        warning_message="",
        model_info=None,
        error_message="",
    )
    data.update(over)
    return types.SimpleNamespace(**data)


def _agent(**over):
    data = dict(model=MODEL, provider="custom", base_url=BASE + "/", api_key="k", api_mode="chat_completions")
    data.update(over)
    return types.SimpleNamespace(**data)


def _session(agent=None, **extra):
    return {
        "agent": agent,
        "session_key": "session-key",
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": False,
        "attached_images": [],
        "image_counter": 0,
        "cols": 80,
        "slash_worker": None,
        **extra,
    }


# ── no-op detection ──────────────────────────────────────────────────────


def test_same_model_and_endpoint_is_noop_even_under_named_custom_label():
    assert server._is_noop_model_switch(_agent(), _result())


@pytest.mark.parametrize(
    "result_over, agent_over",
    [
        ({"new_model": "other"}, {}),
        ({"base_url": "http://10.0.0.9/v1"}, {}),
        ({"target_provider": "openrouter"}, {}),
        ({"api_mode": "responses"}, {}),
        ({"api_key": "rotated"}, {}),
        ({}, {"provider": "openrouter"}),
    ],
)
def test_any_runtime_change_is_not_noop(result_over, agent_over):
    assert not server._is_noop_model_switch(_agent(**agent_over), _result(**result_over))


def test_no_agent_is_never_noop():
    assert not server._is_noop_model_switch(None, _result())


def test_key_cmd_credentials_compare_by_command():
    same = server._same_credential(CommandTokenSource("cat a"), CommandTokenSource("cat a"))
    other = server._same_credential(CommandTokenSource("cat a"), CommandTokenSource("cat b"))
    assert same and not other
    entra = lambda: "t"  # noqa: E731
    assert server._same_credential(entra, entra)
    assert not server._same_credential(lambda: "t", entra)
    assert not server._same_credential("", "live-key")


# ── _apply_model_switch skips the swap for a no-op pick ──────────────────


def test_noop_pick_pins_session_without_swapping(monkeypatch):
    calls = []

    class Agent:
        model = MODEL
        provider = "custom"
        base_url = BASE
        api_key = "k"
        api_mode = "chat_completions"

        def switch_model(self, **_kw):
            calls.append("switch_model")

    agent = Agent()
    session = _session(agent=agent, one_turn_model_restore={"x": 1})
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **_kw: _result())
    for name in ("_restart_slash_worker", "_persist_live_session_system_prompt", "_append_model_switch_marker"):
        monkeypatch.setattr(server, name, lambda *a, _n=name, **k: calls.append(_n))
    monkeypatch.setattr(server, "_persist_live_session_runtime", lambda s: calls.append("runtime"))
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(
        "hermes_cli.context_switch_guard.merge_preflight_compression_warning",
        lambda *a, **k: calls.append("preflight"),
    )

    out = server._apply_model_switch("sid", session, f"{MODEL} --provider {PROVIDER}")

    assert out["confirm_required"] is False
    assert calls == ["runtime"]
    assert agent.provider == PROVIDER
    assert session["model_override"]["model"] == MODEL
    assert session["model_override"]["provider"] == PROVIDER
    assert "one_turn_model_restore" not in session


def test_real_switch_still_swaps(monkeypatch):
    calls = []

    class Agent:
        model = "old-model"
        provider = "openrouter"
        base_url = "https://openrouter.ai/api/v1"
        api_key = "k"
        api_mode = "chat_completions"

        def switch_model(self, **kw):
            calls.append("switch_model")
            self.model = kw["new_model"]

    session = _session(agent=Agent())
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **_kw: _result())
    for name in ("_restart_slash_worker", "_persist_live_session_system_prompt", "_persist_live_session_runtime", "_append_model_switch_marker"):
        monkeypatch.setattr(server, name, lambda *a, **k: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)

    server._apply_model_switch("sid", session, f"{MODEL} --provider {PROVIDER}")
    assert calls == ["switch_model"]


# ── config.set does not wait for an in-flight build of the same model ────


def _inflight_session(**extra):
    ready = threading.Event()
    return _session(agent=None, agent_ready=ready, agent_build_started=True, **extra)


def test_pick_of_inflight_build_target_returns_without_waiting(monkeypatch):
    session = _inflight_session(model_override={"model": MODEL, "provider": PROVIDER})
    server._sessions["sid"] = session
    monkeypatch.setattr(server, "_pending_switch_selection_warning", lambda *a: None)
    waited = []
    session["agent_ready"].wait = lambda timeout=None: waited.append(timeout) or False
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "config.set",
                "params": {"session_id": "sid", "key": "model", "value": f"{MODEL} --provider {PROVIDER}"},
            }
        )
    finally:
        server._sessions.clear()
    assert resp["result"]["value"] == MODEL
    assert resp["result"]["confirm_required"] is False
    assert waited == []
    assert session["pending_model_switch"]["raw"] == f"{MODEL} --provider {PROVIDER}"


def test_inflight_target_comes_from_config_without_override(monkeypatch):
    session = _inflight_session()
    monkeypatch.setattr(server, "_resolve_model", lambda: MODEL)
    monkeypatch.setattr(
        "hermes_cli.config.load_config", lambda: {"model": {"default": MODEL, "provider": PROVIDER}}
    )
    assert server._inflight_build_target(session) == (MODEL, PROVIDER)
    session["agent_ready"].set()
    assert server._inflight_build_target(session) is None


def test_different_pick_during_build_keeps_blocking_path(monkeypatch):
    session = _inflight_session(model_override={"model": MODEL, "provider": PROVIDER})
    server._sessions["sid"] = session
    waited = []
    session["agent_ready"].wait = lambda timeout=None: waited.append(timeout) or False
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "config.set",
                "params": {"session_id": "sid", "key": "model", "value": "gpt-5 --provider openai"},
            }
        )
    finally:
        server._sessions.clear()
    assert waited, "a different model must still settle the in-flight build first"
    assert "error" in resp
    assert "pending_model_switch" not in session


def test_guarded_pick_is_not_queued(monkeypatch):
    session = _inflight_session(model_override={"model": MODEL, "provider": PROVIDER})
    monkeypatch.setattr(server, "_pending_switch_selection_warning", lambda *a: "expensive")
    flags = types.SimpleNamespace(model_input=MODEL, explicit_provider=PROVIDER, is_global=False, is_once=False)
    assert server._queue_pick_matching_inflight_build("1", session, "v", flags, confirmed=False) is None
    assert server._queue_pick_matching_inflight_build("1", session, "v", flags, confirmed=True) is not None


# ── first-turn prewarm ───────────────────────────────────────────────────


@pytest.fixture()
def fresh_prewarm(monkeypatch):
    monkeypatch.setattr(server, "_first_turn_prewarm_started", threading.Event())
    monkeypatch.delenv("HERMES_DISABLE_FIRST_TURN_PREWARM", raising=False)
    yield


def test_prewarm_is_off_under_pytest(fresh_prewarm):
    assert server._start_first_turn_prewarm() is None


def test_prewarm_runs_every_step_once_and_survives_failures(fresh_prewarm, monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    ran = []

    def boom():
        ran.append("boom")
        raise RuntimeError("offline")

    monkeypatch.setattr(
        server,
        "_first_turn_prewarm_steps",
        lambda: [("a", lambda: ran.append("a")), ("boom", boom), ("b", lambda: ran.append("b"))],
    )
    thread = server._start_first_turn_prewarm()
    assert thread is not None and thread.daemon
    thread.join(5)
    assert ran == ["a", "boom", "b"]
    assert server._start_first_turn_prewarm() is None


def test_prewarm_can_be_disabled(fresh_prewarm, monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("HERMES_DISABLE_FIRST_TURN_PREWARM", "1")
    assert server._start_first_turn_prewarm() is None
