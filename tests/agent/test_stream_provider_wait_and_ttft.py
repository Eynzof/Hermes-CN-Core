"""Regression tests for P-195: early streaming provider_wait heartbeat without thinking_callback pollution.

Verifies:
- Streaming first_chunk wait emits throttled status_callback("provider_wait", ...) starting at 20s
  (configurable via HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS, <=0 disables).
- Wait notices and early heartbeats NEVER call thinking_callback when a live UI status_callback
  channel is wired (including tui_gateway sessions whose stored source/platform is "cli").
- First chunk arrival stops pre-first-chunk provider_wait heartbeats and clears wait state without
  calling thinking_callback.
- Pure CLI (no status_callback) keeps routing _emit_wait_notice through thinking_callback.
- Messaging platforms (e.g. telegram) never receive provider_wait heartbeats on status_callback.
"""

from __future__ import annotations

from types import SimpleNamespace

from agent import chat_completion_helpers as h
from agent.status_output import StatusOutputMixin
from gateway.config import Platform
from gateway.run import _prepare_gateway_status_message
import tui_gateway.server as srv


class _StatusAgent(StatusOutputMixin):
    log_prefix = ""
    suppress_status_output = True
    _print_fn = None

    def __init__(self, *, platform: str = "desktop", status_callback=None, thinking_callback=None):
        self.platform = platform
        self.base_url = "https://example.com/v1"
        self.provider = "custom"
        self._interrupt_requested = False
        self.status_callback = status_callback
        self.thinking_callback = thinking_callback
        self.activities: list[str] = []

    def _touch_activity(self, desc: str = "", **_kwargs):
        self.activities.append(desc)


def _run_stream_monitor(
    monkeypatch,
    agent,
    *,
    end_at: float,
    first_chunk_at: float | None = None,
    step: float = 0.3,
    stale_timeout: float = 180.0,
):
    call = h._StreamingCall.__new__(h._StreamingCall)
    now = [1000.0]
    call.agent = agent
    call.api_kwargs = {"model": "local-test-model"}
    call.last_chunk_time = {"t": now[0]}
    call._stream_stale_timeout = stale_timeout
    call.clients = SimpleNamespace(diag={"first_chunk_at": None})
    monkeypatch.setattr(h.time, "time", lambda: now[0])

    class _FakeDone:
        def is_set(self):
            return now[0] >= 1000.0 + end_at

        def wait(self, timeout):
            now[0] = round(now[0] + step, 3)
            if first_chunk_at is not None and now[0] >= 1000.0 + first_chunk_at:
                if call.clients.diag["first_chunk_at"] is None:
                    call.clients.diag["first_chunk_at"] = now[0]
                    call.last_chunk_time["t"] = now[0]

    call._call_done = _FakeDone()
    call._monitor_loop()
    return now


def test_stream_monitor_emits_early_throttled_provider_wait_and_never_calls_thinking(monkeypatch):
    monkeypatch.delenv("HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS", raising=False)
    status_events: list[tuple[float, str, str]] = []
    thinking_events: list[str] = []
    clock = [1000.0]

    agent = _StatusAgent(
        platform="desktop",
        status_callback=lambda kind, text: status_events.append((round(clock[0] - 1000.0, 2), kind, text)),
        thinking_callback=thinking_events.append,
    )

    call = h._StreamingCall.__new__(h._StreamingCall)
    call.agent = agent
    call.api_kwargs = {"model": "local-test-model"}
    call.last_chunk_time = {"t": clock[0]}
    call._stream_stale_timeout = 180.0
    call.clients = SimpleNamespace(diag={"first_chunk_at": None})
    monkeypatch.setattr(h.time, "time", lambda: clock[0])

    class _FakeDone:
        def is_set(self):
            return clock[0] >= 1085.0

        def wait(self, timeout):
            clock[0] = round(clock[0] + 1.0, 3)

    call._call_done = _FakeDone()
    call._monitor_loop()

    # Never borrows thinking_callback (protects reasoning body and TTFT).
    assert thinking_events == []

    # Triggered early (~20s), throttled (~40s), 60s wait notice without duplicate burst, then ~80s.
    provider_waits = [(elapsed, text) for elapsed, kind, text in status_events if kind == "provider_wait"]
    assert len(provider_waits) == 4, provider_waits
    assert provider_waits[0][0] == 20.0
    assert "local-test-model" in provider_waits[0][1] and "20 秒" in provider_waits[0][1]
    assert provider_waits[1][0] == 40.0
    assert "40 秒" in provider_waits[1][1]
    assert provider_waits[2][0] == 60.0
    assert "waiting on local-test-model" in provider_waits[2][1]
    assert provider_waits[3][0] == 80.0
    assert "1 分 20 秒" in provider_waits[3][1]


def test_stream_monitor_stops_early_provider_wait_after_first_chunk_and_never_polls_thinking(monkeypatch):
    monkeypatch.delenv("HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS", raising=False)
    status_events: list[tuple[str, str]] = []
    thinking_events: list[str] = []
    agent = _StatusAgent(
        platform="tui",
        status_callback=lambda kind, text: status_events.append((kind, text)),
        thinking_callback=thinking_events.append,
    )

    _run_stream_monitor(monkeypatch, agent, end_at=65.0, first_chunk_at=25.0, step=1.0)

    # One early provider_wait at 20s before first_chunk_at=25s; none after chunks begin.
    assert len(status_events) == 1
    assert status_events[0][0] == "provider_wait"
    assert "local-test-model" in status_events[0][1]
    assert thinking_events == []


def test_stream_monitor_late_wake_throttles_without_burst_and_zero_interval_disables_early_heartbeat(monkeypatch):
    # Late wake jump (0s -> 55s in one step): only one provider_wait emitted, not catch-up for 20s + 40s.
    monkeypatch.delenv("HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS", raising=False)
    status_events: list[tuple[str, str]] = []
    thinking_events: list[str] = []
    agent = _StatusAgent(
        platform="desktop",
        status_callback=lambda kind, text: status_events.append((kind, text)),
        thinking_callback=thinking_events.append,
    )
    _run_stream_monitor(monkeypatch, agent, end_at=55.0, step=55.0)
    assert len(status_events) == 1
    assert status_events[0][0] == "provider_wait"
    assert thinking_events == []

    # Setting interval <= 0 disables early heartbeat while keeping 60s wait notice on status_callback.
    monkeypatch.setenv("HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS", "0")
    status_events.clear()
    _run_stream_monitor(monkeypatch, agent, end_at=62.0, step=1.0)
    assert len(status_events) == 1
    assert status_events[0][0] == "provider_wait"
    assert "60s waiting for the first stream chunk" in status_events[0][1]
    assert thinking_events == []


def test_tui_gateway_callbacks_route_wait_notices_to_status_update_even_for_cli_source(monkeypatch):
    frames: list[dict] = []
    monkeypatch.setattr(srv, "write_json", lambda frame: frames.append(frame) or True)
    monkeypatch.setitem(srv._sessions, "resumed-cli", {"profile_home": None, "agent": None})

    # Desktop resuming a session whose stored source/platform is "cli".
    agent = _StatusAgent(platform="cli")
    for key, cb in srv._agent_cbs("resumed-cli").items():
        setattr(agent, key, cb)

    agent._emit_wait_notice("⏳ waiting on local-test-model — 60s waiting for the first stream chunk")
    agent._emit_wait_notice("")

    types = [f["params"]["type"] for f in frames]
    assert "thinking.delta" not in types
    assert types == ["status.update"]
    assert frames[0]["params"]["payload"] == {
        "kind": "provider_wait",
        "text": "⏳ waiting on local-test-model — 60s waiting for the first stream chunk",
    }


def test_pure_cli_without_status_callback_preserves_thinking_callback_fallback():
    thinking_events: list[str] = []
    agent = _StatusAgent(platform="cli", status_callback=None, thinking_callback=thinking_events.append)

    agent._emit_wait_notice("⏳ waiting on local-test-model — 60s waiting for the first stream chunk")
    agent._emit_wait_notice("")

    assert thinking_events == [
        "⏳ waiting on local-test-model — 60s waiting for the first stream chunk",
        "",
    ]
    assert agent.activities[0].startswith("⏳ waiting on local-test-model")


def test_messaging_platform_suppresses_stream_provider_wait_heartbeats(monkeypatch):
    monkeypatch.delenv("HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS", raising=False)
    status_events: list[tuple[str, str]] = []
    agent = _StatusAgent(
        platform="telegram",
        status_callback=lambda kind, text: status_events.append((kind, text)),
        thinking_callback=None,
    )

    _run_stream_monitor(monkeypatch, agent, end_at=65.0, step=1.0)

    assert status_events == []
    assert _prepare_gateway_status_message(Platform.TELEGRAM, "provider_wait", "仍在等待模型响应（已 20 秒）…") is None
    assert _prepare_gateway_status_message(Platform.LOCAL, "provider_wait", "仍在等待模型响应（已 20 秒）…") == "仍在等待模型响应（已 20 秒）…"


def test_canonical_local_viewer_turn_wires_provider_status_channel_without_thinking_delta():
    from gateway import local_viewer_events
    from gateway.run_turn_runner import TurnRunner

    published: list[tuple[str, dict]] = []
    turn = object.__new__(TurnRunner)
    turn._ctx = SimpleNamespace(
        source=SimpleNamespace(platform=Platform.LOCAL, chat_id="local-chat"),
        mute_notification_reply=False,
        user_config={},
        progress_callback=lambda *a, **k: None,
        native_tool_start_callback=None,
        native_tool_complete_callback=None,
        voice_ack_callback=None,
        _voice_ack_guild=[None],
        _native_slack_task_cards=False,
        _hooks_ref=SimpleNamespace(loaded_hooks=False),
        _step_callback_sync=None,
        _event_callback_sync=None,
        _status_callback_sync=turn._status_callback_sync,
        _status_adapter=SimpleNamespace(),
        _thinking_enabled=False,
        agent_holder=[None],
        tools_holder=[None],
        process_task_id=None,
        process_baseline=frozenset(),
        session_id="s-local",
        session_key="k-local",
        run_generation=1,
        voice_turn=False,
        _run_still_current=lambda: True,
    )
    turn._runner = SimpleNamespace(
        _consume_pending_turn_sidecar_notes=lambda _k: [],
        _reply_will_be_spoken=lambda *_a: False,
    )
    turn._approval_owner = (
        SimpleNamespace(
            sessions={"s-local": SimpleNamespace(tool_progress_mode=None)},
            adopt_agent=lambda *_a: None,
        ),
        "s-local",
        1,
    )
    turn._publish_execution = lambda kind, payload: published.append((kind, payload)) or True

    agent = _StatusAgent(platform="cli")
    turn._wire_turn_agent_callbacks(agent, {}, None, None, None, False)
    local_viewer_events.wire(turn, agent)

    agent._emit_wait_notice("⏳ waiting on local-test-model — 60s waiting for the first stream chunk")

    assert [kind for kind, _ in published] == ["status.update"]
    assert published[0][1] == {
        "kind": "provider_wait",
        "text": "⏳ waiting on local-test-model — 60s waiting for the first stream chunk",
    }
