"""[CN-fork] P-041: the Desktop/TUI turn inactivity watchdog (tui_gateway/turn_watchdog.py)."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from tui_gateway import server, server_requests, turn_watchdog

THRESHOLD = 0.2
POLL = 0.01


class _Agent:
    def __init__(self, idle: float | None) -> None:
        self.idle = idle
        self.interrupted = threading.Event()

    def get_activity_summary(self) -> dict:
        return {"seconds_since_activity": self.idle}

    def interrupt(self, _reason: str) -> None:
        self.interrupted.set()


@pytest.fixture
def fired(monkeypatch):
    events: list = []
    outcomes: list = []
    monkeypatch.setattr(server, "_emit", lambda etype, sid, payload=None: events.append((etype, sid, payload)))
    monkeypatch.setattr(server, "_record_turn_outcome", lambda session, **kw: outcomes.append(kw))
    monkeypatch.setattr(server, "_clear_inflight_turn", lambda session: session.update(inflight_turn=None))
    monkeypatch.setattr(server_requests, "open_requests", lambda sid: [])
    monkeypatch.setattr(server_requests, "pending_kind", lambda sid: "")
    return events, outcomes


def _session(agent) -> dict:
    return {"running": True, "agent": agent, "history_lock": threading.RLock(), "inflight_turn": {"turn_id": "t1"}}


def test_an_idle_turn_is_ended_and_its_failure_stored(fired):
    events, outcomes = fired
    agent = _Agent(idle=3600.0)
    session = _session(agent)
    stop = turn_watchdog.start("s1", session, threshold=THRESHOLD, poll_seconds=POLL)
    try:
        assert agent.interrupted.wait(2), "an idle turn was not interrupted"
    finally:
        stop()
    assert session["running"] is False and session["inflight_turn"] is None
    assert [e[0] for e in events] == ["error"]
    assert outcomes[0]["status"] == "error"
    assert outcomes[0]["error_surface"]["code"] == "turn_timeout"


def test_an_active_agent_is_left_alone(fired):
    agent = _Agent(idle=0.0)
    stop = turn_watchdog.start("s1", _session(agent), threshold=THRESHOLD, poll_seconds=POLL)
    try:
        assert not agent.interrupted.wait(4 * THRESHOLD), "an active turn was interrupted"
    finally:
        stop()


def test_stopping_with_the_turn_ends_the_watch(fired):
    agent = _Agent(idle=3600.0)
    stop = turn_watchdog.start("s1", _session(agent), threshold=1.0, poll_seconds=POLL)
    stop()
    assert not agent.interrupted.wait(1.5)


def test_waiting_on_a_person_pauses_it_and_the_answer_rearms_it(fired, monkeypatch):
    """A clarify open longer than the window must not end the turn; after it is answered the turn
    gets a full window again (the agent's own clock kept running while it waited)."""
    open_now = [{"method": "clarify"}]
    monkeypatch.setattr(server_requests, "open_requests", lambda sid: list(open_now))
    agent = _Agent(idle=3600.0)
    stop = turn_watchdog.start("s1", _session(agent), threshold=THRESHOLD, poll_seconds=POLL)
    try:
        assert not agent.interrupted.wait(3 * THRESHOLD), "a pending clarification was interrupted"
        answered_at = time.monotonic()
        open_now.clear()
        assert agent.interrupted.wait(2), "a stall after the answer went undetected"
        assert time.monotonic() - answered_at >= THRESHOLD
    finally:
        stop()


def test_a_window_read_does_not_pause_it(fired, monkeypatch):
    monkeypatch.setattr(server_requests, "open_requests", lambda sid: [{"method": "window.read"}])
    monkeypatch.setattr(server_requests, "pending_kind", lambda sid: "window.read")
    agent = _Agent(idle=3600.0)
    stop = turn_watchdog.start("s1", _session(agent), threshold=THRESHOLD, poll_seconds=POLL)
    try:
        assert agent.interrupted.wait(2), "a GUI read masked a stalled turn"
    finally:
        stop()


def test_a_person_behind_an_older_window_read_still_pauses_it(fired, monkeypatch):
    monkeypatch.setattr(server_requests, "open_requests", lambda sid: [{"method": "window.read"}, {"method": "approval"}])
    monkeypatch.setattr(server_requests, "pending_kind", lambda sid: "window.read")
    assert turn_watchdog.waiting_on_person("s1")


def test_without_an_activity_summary_elapsed_time_is_the_clock(fired):
    class _Bare:
        def __init__(self):
            self.interrupted = threading.Event()

        def interrupt(self, _reason):
            self.interrupted.set()

    agent = _Bare()
    stop = turn_watchdog.start("s1", _session(agent), threshold=THRESHOLD, poll_seconds=POLL)
    try:
        assert agent.interrupted.wait(2)
    finally:
        stop()


@pytest.mark.parametrize(("cfg", "expected"), [
    ({}, 600), ({"gateway": {}}, 600), ({"gateway": {"turn_watchdog_seconds": 90}}, 90),
    ({"gateway": {"turn_watchdog_seconds": 0}}, 0), ({"gateway": {"turn_watchdog_seconds": -5}}, 0),
    ({"gateway": {"turn_watchdog_seconds": "soon"}}, 600), ({"gateway": {"turn_watchdog_seconds": True}}, 600),
    (None, 600)])
def test_configured_seconds(cfg, expected):
    assert turn_watchdog.configured_seconds(cfg) == expected


def test_zero_turns_it_off(monkeypatch):
    monkeypatch.setattr(server, "_load_cfg", lambda: {"gateway": {"turn_watchdog_seconds": 0}})
    monkeypatch.setattr(turn_watchdog, "threading", SimpleNamespace(
        Event=lambda: pytest.fail("a disabled watchdog must not start a watch")))
    turn_watchdog.start("s1", _session(_Agent(idle=3600.0)))()


def test_an_inline_thread_stub_does_not_hold_the_turn(monkeypatch):
    """Turn tests swap ``threading.Thread`` for a synchronous stub; the watch must still run beside the turn."""
    class _Inline:
        def __init__(self, target, **_kwargs):
            self._target = target

        def start(self):
            self._target()

    caller = threading.Thread  # the real class, taken before the swap
    monkeypatch.setattr(threading, "Thread", _Inline)
    stops: list = []
    starter = caller(target=lambda: stops.append(
        turn_watchdog.start("s1", _session(_Agent(idle=0.0)), threshold=600, poll_seconds=0.01)), daemon=True)
    starter.start()
    starter.join(5)
    assert not starter.is_alive(), "start() ran the watch inline and held the turn"
    stops[0]()

