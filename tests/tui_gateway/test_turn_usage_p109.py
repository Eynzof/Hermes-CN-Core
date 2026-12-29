"""[CN-fork] P-109: message.complete carries this turn's usage, not only the
session-cumulative counters.

Reproduces the Desktop telemetry bug: summing each turn's ``usage`` (which is
cumulative) over a 3-turn session counted 1+2+3 times the real tokens. With
``turn_usage`` the per-turn values add up to the session total.
"""

import threading
import types

from tui_gateway import server


class _ImmediateThread:
    def __init__(self, target=None, daemon=None, **_kw):
        self._target = target

    def start(self):
        self._target()


def _session(agent):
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
        "show_reasoning": False,
        "tool_progress_mode": "all",
    }


class _Agent:
    model = "deepseek-v4"
    provider = "deepseek"

    def __init__(self, per_turn):
        self._per_turn = list(per_turn)
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        self.session_total_tokens = 0
        self.session_cache_read_tokens = 0
        self.session_cache_write_tokens = 0
        self.session_reasoning_tokens = 0
        self.session_api_calls = 0

    def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
        tokens, calls = self._per_turn.pop(0)
        self.session_input_tokens += tokens - 10
        self.session_output_tokens += 10
        self.session_total_tokens += tokens
        self.session_cache_read_tokens += 5
        self.session_api_calls += calls
        return {"final_response": "ok", "messages": [], "completed": True}


def _run_turns(monkeypatch, agent, n):
    completes = []
    monkeypatch.setattr(
        server,
        "_emit",
        lambda event, sid, payload=None: completes.append(payload) if event == "message.complete" else None,
    )
    monkeypatch.setattr(server.threading, "Thread", _ImmediateThread)
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_get_db", lambda: None)
    server._sessions["sid"] = _session(agent)
    try:
        for i in range(n):
            server.handle_request(
                {"id": str(i), "method": "prompt.submit", "params": {"session_id": "sid", "text": f"turn {i}"}}
            )
    finally:
        server._sessions.pop("sid", None)
    return completes


def test_turn_usage_is_per_turn_and_sums_to_session_total(monkeypatch):
    agent = _Agent([(100, 1), (150, 2), (200, 1)])
    completes = _run_turns(monkeypatch, agent, 3)
    assert len(completes) == 3

    turns = [c["turn_usage"] for c in completes]
    assert [t["total"] for t in turns] == [100, 150, 200]
    assert [t["calls"] for t in turns] == [1, 2, 1]
    assert [t["cache_read"] for t in turns] == [5, 5, 5]
    assert all(t["provider"] == "deepseek" and t["model"] == "deepseek-v4" for t in turns)

    # usage stays cumulative (status bar / context gauge rely on it) …
    assert [c["usage"]["total"] for c in completes] == [100, 250, 450]
    # … which is exactly what used to be double counted: 100+250+450 = 800.
    assert sum(c["usage"]["total"] for c in completes) == 800
    assert sum(t["total"] for t in turns) == agent.session_total_tokens == 450


def test_turn_usage_takes_current_counters_after_reset():
    agent = types.SimpleNamespace(
        provider="zai", model="glm-5.4",
        session_input_tokens=0, session_output_tokens=0, session_total_tokens=500,
        session_cache_read_tokens=0, session_cache_write_tokens=0,
        session_reasoning_tokens=0, session_api_calls=3,
    )
    session = {}
    server._mark_turn_usage_baseline(session, agent)
    agent.session_total_tokens = 40  # counters reset mid-turn (/new, rebuilt agent)
    agent.session_api_calls = 1
    turn = server._turn_usage(session, agent)
    assert turn["total"] == 40 and turn["calls"] == 1 and turn["provider"] == "zai"


def test_turn_usage_absent_without_baseline():
    assert server._turn_usage({}, types.SimpleNamespace(session_total_tokens=5)) is None


def test_terminal_error_complete_carries_turn_usage(monkeypatch):
    payloads = []
    monkeypatch.setattr(
        server, "_emit",
        lambda event, sid, payload=None: payloads.append(payload) if event == "message.complete" else None,
    )
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    agent = types.SimpleNamespace(
        provider="openrouter", model="claude-opus-5-5",
        session_input_tokens=0, session_output_tokens=0, session_total_tokens=1_000,
        session_cache_read_tokens=0, session_cache_write_tokens=0,
        session_reasoning_tokens=0, session_api_calls=4,
    )
    session = _session(agent)
    server._mark_turn_usage_baseline(session, agent)
    agent.session_total_tokens = 1_030
    agent.session_api_calls = 5
    server._emit_terminal_turn_error("sid", session, RuntimeError("boom"))
    assert payloads and payloads[-1]["status"] == "error"
    assert payloads[-1]["turn_usage"]["total"] == 30
    assert payloads[-1]["turn_usage"]["calls"] == 1
    assert payloads[-1]["turn_usage"]["provider"] == "openrouter"


def test_cache_hit_does_not_reset_the_embedded_turn_baseline():
    agent = _Agent([])
    agent.session_prompt_tokens = agent.session_cache_read_tokens = 100
    agent.session_completion_tokens = agent.session_output_tokens = 10
    agent.session_total_tokens = 110
    agent.session_api_calls = 1
    session = _session(agent)
    server._mark_turn_usage_baseline(session, agent)
    usage = server._get_usage(agent)
    assert (usage["input"], usage["cache_read"], usage["cache_write"]) == (0, 100, 0)

    agent.session_input_tokens = 20
    agent.session_prompt_tokens = 120
    agent.session_completion_tokens = agent.session_output_tokens = 15
    agent.session_total_tokens = 135
    agent.session_api_calls = 2
    turn = server._turn_usage(session, agent)
    assert (turn["input"], turn["output"], turn["cache_read"], turn["total"]) == (20, 5, 0, 25)
