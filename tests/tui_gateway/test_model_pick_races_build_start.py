"""A pick that is resolving while the pre-warm timer starts the agent build must still win."""
import threading
from types import SimpleNamespace

from tui_gateway import server


def test_build_started_while_the_pick_resolves_runs_the_picked_model(monkeypatch):
    sid = "pick-races-build-start"
    ready = threading.Event()
    session = {"agent": None, "agent_error": None, "agent_ready": ready, "session_key": sid, "running": False}
    calls = []
    call_kwargs = []

    def apply(_sid, current, _value, **kwargs):
        calls.append(current["agent"] is not None)
        call_kwargs.append(kwargs)
        if len(calls) == 1:
            # The timer fires here: the build has read the session, which has no pin yet.
            current["agent_build_started"] = True

            def publish():
                current["agent"] = SimpleNamespace(model="default", provider="custom")
                ready.set()

            threading.Timer(0.05, publish).start()
        else:
            current["agent"].model = "selected"
        current["model_override"] = {"model": "selected", "provider": "deepseek"}
        return {"value": "selected", "warning": ""}

    monkeypatch.setattr(server, "_apply_model_switch", apply)
    monkeypatch.setitem(server._sessions, sid, session)
    response = server.handle_request({
        "id": "pick", "method": "config.set",
        "params": {"session_id": sid, "key": "model", "value": "selected --provider deepseek"}})
    assert ready.wait(3)
    assert response["result"]["value"] == "selected"
    assert "deferred" not in response["result"]
    assert session["agent"].model == "selected", "Core confirmed the pick but the agent runs the old model"
    assert calls == [False, True]
    assert call_kwargs[1].get("confirm_expensive_model") is True
    assert call_kwargs[1].get("count_switch") is False


def test_pick_in_a_reopened_chat_starts_and_settles_its_build_first(monkeypatch):
    sid = "pick-in-reopened-chat"
    ready = threading.Event()
    stored = {"model": "stored", "provider": "deepseek"}
    session = {"agent": None, "agent_error": None, "agent_ready": ready, "session_key": sid, "running": False,
               "model_override": stored, "resume_runtime_overrides": {"model_override": stored}}
    order = []

    def start(_sid, current):
        # What the real build does: the stored route wins over anything pinned on the session.
        order.append("build")
        current["agent_build_started"] = True

        def publish():
            current["agent"] = SimpleNamespace(model=stored["model"], provider="deepseek")
            ready.set()

        threading.Timer(0.05, publish).start()

    def apply(_sid, current, _value, **_kwargs):
        order.append("switch")
        assert current["agent"] is not None, "the pick was applied before the stored-route build settled"
        current["agent"].model = "selected"
        return {"value": "selected", "warning": ""}

    monkeypatch.setattr(server, "_start_agent_build", start)
    monkeypatch.setattr(server, "_apply_model_switch", apply)
    monkeypatch.setitem(server._sessions, sid, session)
    response = server.handle_request({
        "id": "pick", "method": "config.set",
        "params": {"session_id": sid, "key": "model", "value": "selected --provider deepseek"}})
    assert response["result"]["value"] == "selected"
    assert order == ["build", "switch"]
    assert session["agent"].model == "selected"


def test_a_build_slower_than_the_wait_keeps_the_pick_for_the_turn_start(monkeypatch):
    class NeverReady(threading.Event):
        def wait(self, timeout=None):
            return False

    sid = "pick-outlasted-by-build"
    session = {"agent": None, "agent_error": None, "agent_ready": NeverReady(), "session_key": sid, "running": False}

    def apply(_sid, current, _value, **_kwargs):
        current["agent_build_started"] = True
        return {"value": "selected", "warning": ""}

    monkeypatch.setattr(server, "_apply_model_switch", apply)
    monkeypatch.setitem(server._sessions, sid, session)
    response = server.handle_request({
        "id": "pick", "method": "config.set",
        "params": {"session_id": sid, "key": "model", "value": "selected --provider deepseek"}})
    assert response["result"]["value"] == "selected"
    assert response["result"]["deferred"] is True
    assert session["pending_model_switch"]["display_model"] == "selected"
    assert session["pending_model_switch"]["display_provider"] == "deepseek"
    assert session["pending_model_switch"]["confirm_expensive_model"] is True


def test_confirm_required_pick_does_not_wait_when_build_starts(monkeypatch):
    class NeverReady(threading.Event):
        def wait(self, timeout=None):
            raise AssertionError("confirm_required pick must return immediately without waiting for the build")

    sid = "pick-confirm-required-during-build"
    session = {"agent": None, "agent_error": None, "agent_ready": NeverReady(), "session_key": sid, "running": False}
    calls = 0

    def apply(_sid, current, _value, **_kwargs):
        nonlocal calls
        calls += 1
        current["agent_build_started"] = True
        return {"value": "expensive", "warning": "costs more", "confirm_required": True, "confirm_message": "costs more"}

    monkeypatch.setattr(server, "_apply_model_switch", apply)
    monkeypatch.setitem(server._sessions, sid, session)
    response = server.handle_request({
        "id": "pick", "method": "config.set",
        "params": {"session_id": sid, "key": "model", "value": "expensive --provider deepseek"}})
    assert calls == 1
    assert response["result"]["confirm_required"] is True
    assert "deferred" not in response["result"]
    assert "pending_model_switch" not in session


def test_failed_build_started_during_pick_keeps_pinned_override(monkeypatch):
    sid = "pick-failed-build-during-resolve"
    ready = threading.Event()
    session = {"agent": None, "agent_error": None, "agent_ready": ready, "session_key": sid, "running": False}
    calls = 0

    def apply(_sid, current, _value, **_kwargs):
        nonlocal calls
        calls += 1
        current["agent_build_started"] = True
        current["agent_error"] = "provider unavailable"
        ready.set()
        current["model_override"] = {"model": "selected", "provider": "deepseek"}
        return {"value": "selected", "warning": ""}

    monkeypatch.setattr(server, "_apply_model_switch", apply)
    monkeypatch.setitem(server._sessions, sid, session)
    response = server.handle_request({
        "id": "pick", "method": "config.set",
        "params": {"session_id": sid, "key": "model", "value": "selected --provider deepseek"}})
    assert calls == 1
    assert response["result"]["value"] == "selected"
    assert "deferred" not in response["result"]
    assert session["model_override"] == {"model": "selected", "provider": "deepseek"}
