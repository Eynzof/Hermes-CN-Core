"""[CN-fork] P-208: immediate retry wakeup (``session.retry_now``) and structured retry countdown events."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import try_recover_primary_transport
from agent.interrupt_control import (
    InterruptControlMixin,
    get_retry_waiting_event,
    trigger_agent_retry_now,
)
from agent.status_output import ProviderStatusCallback, StatusOutputMixin
from agent.turn_recovery import compute_error_backoff, interruptible_backoff_sleep
from agent.turn_retry_state import TurnRetryState
from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tui_gateway import server as tui_server


class _RetryAgentStub(InterruptControlMixin, StatusOutputMixin):
    def __init__(self) -> None:
        self.log_prefix = ""
        self.model = "demo-model"
        self.provider = "openai"
        self.requested_provider = "openai"
        self.base_url = "https://api.example.invalid/v1"
        self.api_mode = "chat_completions"
        self.api_key = "sk-test"
        self.platform = "desktop"
        self.quiet_mode = True
        self.suppress_status_output = False
        self._print_fn = None
        self._mute_notification_reply = False
        self._mute_post_response = False
        self._executing_tools = False
        self._interrupt_requested = False
        self._interrupt_message = None
        self._tool_interrupt_reason = None
        self._hard_interrupt_requested = threading.Event()
        self._retry_now_event = threading.Event()
        self._retry_waiting = threading.Event()
        self._retry_now_lock = threading.Lock()
        self._pending_redirect = None
        self._pending_redirect_lock = threading.Lock()
        self._pending_steer = None
        self._pending_steer_lock = threading.Lock()
        self._execution_thread_id = None
        self._interrupt_thread_signal_pending = False
        self._active_children = []
        self._active_children_lock = threading.Lock()
        self._fallback_activated = False
        self._primary_runtime = {
            "model": self.model,
            "provider": self.provider,
            "requested_provider": self.requested_provider,
            "base_url": self.base_url,
            "api_mode": self.api_mode,
            "api_key": self.api_key,
            "client_kwargs": {"api_key": self.api_key, "base_url": self.base_url},
            "request_overrides": {},
        }
        self.client = None
        self.status_events: list[tuple[str, object]] = []
        self.phase_events: list[tuple[str, dict]] = []
        self.status_callback = ProviderStatusCallback(
            lambda kind, msg: self.status_events.append((kind, msg))
        )
        self.phase_callback = lambda phase, info: self.phase_events.append((phase, dict(info)))
        self.thinking_callback = None

    def _has_stream_consumers(self) -> bool:
        return False

    def _touch_activity(self, _label: str = "", **_kwargs) -> None:
        return None

    def _adopt_nous_key_before_expiry(self) -> None:
        return None

    def _client_log_context(self) -> str:
        return "ctx"

    def _is_openrouter_url(self) -> bool:
        return False

    def _create_openai_client(self, _kwargs: dict, **_extra):
        return SimpleNamespace(close=lambda: None)

    def _persist_session(self, *_args, **_kwargs) -> None:
        return None

    def _drop_trailing_empty_response_scaffolding(self, _messages) -> None:
        return None


def test_retry_now_wakes_long_backoff_immediately_without_interrupting():
    agent = _RetryAgentStub()
    retry_state = TurnRetryState()
    outcomes: list[object] = []

    def _run_sleep() -> None:
        res = interruptible_backoff_sleep(
            agent,
            30.0,
            retry_state,
            messages=[],
            conversation_history=[],
            api_call_count=1,
            abort_message="aborted",
            interrupt_text="interrupted",
            activity_label="error retry backoff (1/3)",
        )
        outcomes.append(res)

    t0 = time.monotonic()
    worker = threading.Thread(target=_run_sleep, daemon=True)
    worker.start()
    assert get_retry_waiting_event(agent).wait(timeout=2.0), "agent never entered retry wait"

    assert agent.trigger_retry_now() is True
    worker.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert not worker.is_alive()
    assert elapsed < 0.5, f"expected immediate wake, took {elapsed:.3f}s"
    assert outcomes == [None]
    assert agent._interrupt_requested is False
    assert retry_state.restart_with_redirected_messages is False
    # Exiting the wait clears retry waiting state and emits connecting with can_retry_now=False.
    assert agent.trigger_retry_now() is False
    assert any(
        phase == "connecting" and info.get("can_retry_now") is False
        for phase, info in agent.phase_events
    )


def test_retry_now_is_idempotent_when_not_waiting():
    agent = _RetryAgentStub()
    assert agent.trigger_retry_now() is False
    assert trigger_agent_retry_now(agent) is False
    assert agent._interrupt_requested is False


def test_primary_transport_recovery_backoff_wakes_immediately_on_retry_now():
    agent = _RetryAgentStub()

    class ReadTimeout(Exception):
        pass

    results: list[bool] = []

    def _run_recover() -> None:
        results.append(
            try_recover_primary_transport(agent, ReadTimeout("read timed out"), retry_count=3, max_retries=3)
        )

    t0 = time.monotonic()
    worker = threading.Thread(target=_run_recover, daemon=True)
    worker.start()
    assert get_retry_waiting_event(agent).wait(timeout=2.0), "primary recovery never entered retry wait"

    assert agent.trigger_retry_now() is True
    worker.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert results == [True]
    assert elapsed < 0.5
    assert agent._interrupt_requested is False
    assert any(
        phase == "retrying" and info.get("can_retry_now") is True and isinstance(info.get("retry_at_ms"), int)
        for phase, info in agent.phase_events
    )


def test_compute_error_backoff_emits_structured_retry_fields_on_status_and_phase(monkeypatch):
    agent = _RetryAgentStub()
    emitted: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(tui_server, "_emit", lambda et, sid, payload: emitted.append((et, sid, payload)))
    monkeypatch.setattr(tui_server, "_agent_presentation_enabled", lambda *_a, **_k: True)
    agent.status_callback = ProviderStatusCallback(
        lambda kind, text=None: tui_server._agent_status_update("s-retry", kind, text)
    )
    agent.phase_callback = tui_server._phase_callback("s-retry")

    err = RuntimeError("upstream 503")
    err.status_code = 503
    before_ms = int(time.time() * 1000)
    wait_s = compute_error_backoff(
        agent,
        err,
        retry_count=2,
        max_retries=3,
        is_rate_limited=False,
        is_zai_coding_overload=False,
        base_url="https://api.example.invalid/v1",
        model="demo-model",
    )
    after_ms = int((time.time() + wait_s) * 1000)

    status_events = [p for et, sid, p in emitted if et == "status.update" and sid == "s-retry"]
    phase_events = [p for et, sid, p in emitted if et == "turn.phase" and sid == "s-retry"]
    assert status_events, "expected status.update event"
    assert phase_events, "expected turn.phase event"

    for payload in (status_events[-1], phase_events[-1]):
        assert payload["attempt"] == 2
        assert payload["max_attempts"] == 3
        assert payload["retry_in_s"] == round(float(wait_s), 1)
        assert before_ms <= payload["retry_at_ms"] <= after_ms + 500
        assert payload["can_retry_now"] is True


def test_tui_gateway_session_retry_now_rpc(monkeypatch):
    agent = _RetryAgentStub()
    sid = "tui-retry-now-session"
    monkeypatch.setitem(
        tui_server._sessions,
        sid,
        {"agent": agent, "running": True, "history_lock": threading.Lock()},
    )
    handler = tui_server._methods["session.retry_now"]

    # Not waiting -> idempotent {ok: True, woke: False}.
    res_idle = handler("r1", {"session_id": sid})
    assert res_idle["result"] == {"ok": True, "woke": False}

    # Unknown session -> idempotent {ok: True, woke: False}, never errors.
    res_missing = handler("r2", {"session_id": "nonexistent-session"})
    assert res_missing["result"] == {"ok": True, "woke": False}

    # Actively waiting -> wakes immediately and returns {ok: True, woke: True}.
    worker = threading.Thread(
        target=lambda: interruptible_backoff_sleep(
            agent,
            30.0,
            None,
            messages=[],
            conversation_history=[],
            api_call_count=1,
            abort_message="aborted",
            interrupt_text="interrupted",
            activity_label="tui rpc wait",
        ),
        daemon=True,
    )
    worker.start()
    assert get_retry_waiting_event(agent).wait(timeout=2.0)

    res_woke = handler("r3", {"session_id": sid})
    assert res_woke["result"] == {"ok": True, "woke": True}
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert agent._interrupt_requested is False


@pytest.mark.asyncio
async def test_canonical_authority_session_retry_now_rpc(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as db:
        seed_session(db, "s-canon", "test")
        epoch = db.runtime.begin_epoch(instance_id="current")
        authority = SessionAuthority(
            SimpleNamespace(_draining=False),
            profile_id=str(tmp_path),
            instance_id="current",
            epoch=epoch,
            persistence=db,
        )
        authority.sessions["s-canon"] = LiveSession(None, "route")
        conn = AuthorityConnection(authority, object(), {"user_id": "owner"})
        try:
            # Idle session -> idempotent {ok: True, woke: False}.
            idle_resp = await conn.dispatch(
                {"id": 1, "method": "session.retry_now", "params": {"session_id": "s-canon"}}
            )
            assert idle_resp["result"] == {"ok": True, "woke": False}

            # Running session with adopted agent parked in retry backoff -> wakes immediately.
            agent = _RetryAgentStub()
            handle = authority._handle(
                SimpleNamespace(profile_id=str(tmp_path), session_id="s-canon")
            )
            running_handle = SimpleNamespace(
                execution_state="running",
                execution_generation=handle.execution_generation,
            )
            authority._handle = lambda _ref: running_handle
            authority.adopted["s-canon"] = (running_handle.execution_generation, agent)

            worker = threading.Thread(
                target=lambda: interruptible_backoff_sleep(
                    agent,
                    30.0,
                    None,
                    messages=[],
                    conversation_history=[],
                    api_call_count=1,
                    abort_message="aborted",
                    interrupt_text="interrupted",
                    activity_label="canonical rpc wait",
                ),
                daemon=True,
            )
            worker.start()
            assert get_retry_waiting_event(agent).wait(timeout=2.0)

            woke_resp = await conn.dispatch(
                {"id": 2, "method": "session.retry_now", "params": {"session_id": "s-canon"}}
            )
            assert woke_resp["result"] == {"ok": True, "woke": True}
            worker.join(timeout=2.0)
            assert not worker.is_alive()
            assert agent._interrupt_requested is False

            # After waking, calling again is idempotent {ok: True, woke: False}.
            after_resp = await conn.dispatch(
                {"id": 3, "method": "session.retry_now", "params": {"session_id": "s-canon"}}
            )
            assert after_resp["result"] == {"ok": True, "woke": False}
        finally:
            await conn.close()


def test_retry_wait_survives_callable_getattr_and_magicmock_stubs():
    """Bare MagicMock / __getattr__->lambda test stubs must not crash on lock or fake truthy interrupt."""
    from unittest.mock import MagicMock

    class _LambdaStub:
        log_prefix = ""
        model = "stub-model"

        def __getattr__(self, _name):
            return lambda *_a, **_k: None

    stub = _LambdaStub()
    res_stub = interruptible_backoff_sleep(
        stub,
        0.01,
        TurnRetryState(),
        messages=[],
        conversation_history=[],
        api_call_count=1,
        abort_message="aborted",
        interrupt_text="interrupted",
        activity_label="stub wait",
    )
    assert res_stub is None

    mock_agent = MagicMock()
    res_mock = interruptible_backoff_sleep(
        mock_agent,
        0.0,
        None,
        messages=[],
        conversation_history=[],
        api_call_count=1,
        abort_message="aborted",
        interrupt_text="interrupted",
        activity_label="mock wait",
    )
    assert res_mock is None


def test_retry_wait_honors_monkeypatched_time_sleep_slices(monkeypatch):
    """When tests monkeypatch ``time.sleep``, honor 0.2s slices for interrupt, fake-clock, and retry_now hooks."""
    # 1) Interrupt triggered inside patched time.sleep(0.2)
    agent = _RetryAgentStub()
    agent._persist_session = lambda *_a, **_k: None
    agent._save_trajectory = lambda *_a, **_k: None
    agent._cleanup_task_resources = lambda *_a, **_k: None
    seen_interrupt: list[float] = []

    def _interrupt_on_slice(seconds: float) -> None:
        seen_interrupt.append(seconds)
        if seconds == 0.2:
            agent._interrupt_requested = True

    monkeypatch.setattr(time, "sleep", _interrupt_on_slice)
    res = interruptible_backoff_sleep(
        agent,
        10.0,
        None,
        messages=[],
        conversation_history=[],
        api_call_count=1,
        abort_message="aborted",
        interrupt_text="interrupted",
        activity_label="patched sleep interrupt",
    )
    assert res is not None and res["interrupted"] is True
    assert seen_interrupt == [0.2]

    # 2) Fake clock + patched time.sleep completes full backoff duration
    agent2 = _RetryAgentStub()
    clock = {"t": 1_700_000_000.0}
    seen_clock: list[float] = []

    def _advance_clock(seconds: float) -> None:
        seen_clock.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(time, "time", lambda: clock["t"])
    monkeypatch.setattr(time, "sleep", _advance_clock)
    res2 = interruptible_backoff_sleep(
        agent2,
        1.0,
        None,
        messages=[],
        conversation_history=[],
        api_call_count=1,
        abort_message="aborted",
        interrupt_text="interrupted",
        activity_label="patched sleep fake clock",
    )
    assert res2 is None
    assert sum(seen_clock) >= 1.0

    # 3) retry_now still wakes early even when time.sleep is monkeypatched
    agent3 = _RetryAgentStub()
    seen_wake: list[float] = []

    def _wake_on_first_slice(seconds: float) -> None:
        seen_wake.append(seconds)
        assert trigger_agent_retry_now(agent3) is True

    monkeypatch.setattr(time, "sleep", _wake_on_first_slice)
    res3 = interruptible_backoff_sleep(
        agent3,
        30.0,
        None,
        messages=[],
        conversation_history=[],
        api_call_count=1,
        abort_message="aborted",
        interrupt_text="interrupted",
        activity_label="patched sleep wake",
    )
    assert res3 is None
    assert agent3._interrupt_requested is False
    assert seen_wake == [0.2]
