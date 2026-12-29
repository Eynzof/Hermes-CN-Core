"""A native answer withdraws the desktop prompt even when the viewer never polls."""
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from approval import gate, gateway_wait
from gateway.config import Platform
from gateway.session_pending_controls import PendingControls
from tests.gateway.test_local_viewer_events_turn import _turn


def test_settle_while_viewer_holds_event_lock_never_holds_gate(monkeypatch):
    event_lock = threading.RLock()
    contending = threading.Event()
    parked = threading.Event()
    finish = threading.Event()
    frames = []
    native = []

    class EventLock:
        def __enter__(self):
            if finish.is_set():
                contending.set()
            event_lock.acquire()

        def __exit__(self, *_):
            event_lock.release()

    events = SimpleNamespace(lock=EventLock(), publish=lambda sid, data, event_type: frames.append((event_type, data)))
    controls = PendingControls(events)
    live = SimpleNamespace(controls=controls, event_stream=events)
    turn = _turn(Platform.TELEGRAM, [], live=live)
    turn._ctx.session_key = route = "im-settle"
    authority = turn._approval_owner[0]
    authority.check_approval_generation = lambda *a: None
    authority.register_approval = lambda sid, gen, key, data, **kw: controls.register(sid, key, gen, data, **kw)
    turn._render_approval_sync = lambda data: gate.register_gateway_settle(route, data["request_id"], native.append)
    monkeypatch.setattr(gateway_wait._ctx, "_fire_approval_hook", lambda *a, **kw: None)

    def poll(*a, **kw):
        parked.set()
        assert finish.wait(5)
        return "timeout"

    monkeypatch.setattr(gateway_wait, "_poll_event", poll)
    with ThreadPoolExecutor(max_workers=1) as workers:
        for index in range(32):
            parked.clear()
            finish.clear()
            contending.clear()
            decision = workers.submit(gateway_wait._await_gateway_decision, route,
                                      turn._approval_notify_sync, {"command": "test"})
            assert parked.wait(5)
            with event_lock:
                request, data = frames[-1]
                assert request == "approval.request"
                if index % 2:
                    assert gate.resolve_gateway_approval(route, "once", request_id=data["prompt_id"]) == 1
                finish.set()
                # The settle worker must be able to wait for this viewer with the gate fully free.
                assert contending.wait(3)
                assert gate._lock.acquire(timeout=3)
                gate._lock.release()
            assert decision.result(timeout=5)["resolved"] == bool(index % 2)
            assert frames[-1] == ("approval.settled", {"prompt_id": data["prompt_id"], "execution_generation": 1})
            assert native[-1] == ("resolved" if index % 2 else "timeout")
            assert not controls.pending
    assert len(frames) == 64
