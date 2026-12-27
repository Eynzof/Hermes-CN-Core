"""[CN-fork] P-191 behavior tests for gateway.run_wake (system-wake probe, backoff reset, broadcast wake)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.run_wake import signal_reconnect_wake, sleep_or_wake, wake_gateway_runner


@pytest.mark.asyncio
async def test_wake_resets_primary_backoff_skips_paused_and_ensures_watcher():
    active_entry = {"attempts": 6, "next_retry": 99999.0, "paused": False}
    paused_entry = {"attempts": 3, "next_retry": 88888.0, "paused": True}
    ensured = []
    runner = SimpleNamespace(
        adapters={},
        _profile_adapters={},
        _failed_platforms={
            Platform.TELEGRAM: active_entry,
            Platform.DISCORD: paused_entry,
        },
        _profile_failed_platforms={"work": {Platform.MATRIX: object()}},
        _ensure_reconnect_watcher_running=lambda: ensured.append(True),
    )

    result = await wake_gateway_runner(runner, now_fn=lambda: 100.0)
    assert result["ok"] is True
    assert result["debounced"] is False
    assert result["backoff_reset"] == ["telegram", "work:matrix"]
    assert active_entry["attempts"] == 0
    assert active_entry["next_retry"] == 0.0
    assert active_entry["retry_now"] is True
    assert paused_entry["attempts"] == 3
    assert paused_entry["next_retry"] == 88888.0
    assert ensured == [True]


@pytest.mark.asyncio
async def test_wake_debounce_window_and_expiry():
    now = [100.0]
    woke_count = [0]

    class _Adapter:
        async def on_system_wake(self) -> bool:
            woke_count[0] += 1
            return True

    runner = SimpleNamespace(
        adapters={Platform.TELEGRAM: _Adapter()},
        _profile_adapters={},
        _failed_platforms={},
        _profile_failed_platforms={},
    )

    r1 = await wake_gateway_runner(runner, debounce_seconds=2.0, now_fn=lambda: now[0])
    assert r1["debounced"] is False
    assert woke_count[0] == 1

    now[0] = 101.5
    r2 = await wake_gateway_runner(runner, debounce_seconds=2.0, now_fn=lambda: now[0])
    assert r2["debounced"] is True
    assert woke_count[0] == 1

    now[0] = 102.1
    r3 = await wake_gateway_runner(runner, debounce_seconds=2.0, now_fn=lambda: now[0])
    assert r3["debounced"] is False
    assert woke_count[0] == 2


@pytest.mark.asyncio
async def test_wake_probes_live_adapters_respects_health_non_retryable_and_skips_local():
    events: list[str] = []

    class _HealthyAdapter:
        is_connected = True
        send_path_degraded = False
        has_fatal_error = False
        fatal_error_retryable = True

        async def force_reconnect(self) -> None:
            events.append("healthy_should_not_reconnect")

    class _DegradedForceAdapter:
        is_connected = True
        send_path_degraded = True
        has_fatal_error = False
        fatal_error_retryable = True

        async def _force_reconnect(self) -> None:
            events.append("degraded_force_reconnected")

    class _NonRetryableFatalAdapter:
        is_connected = False
        send_path_degraded = True
        has_fatal_error = True
        fatal_error_retryable = False

        async def _force_reconnect(self) -> None:
            events.append("fatal_should_not_reconnect")

    class _HealthCheckFailAdapter:
        platform = Platform.SLACK
        is_connected = True
        send_path_degraded = False
        has_fatal_error = False
        fatal_error_retryable = True
        fatal_code = None

        async def check_health(self) -> bool:
            events.append("health_checked")
            return False

        def _set_fatal_error(self, code: str, msg: str, *, retryable: bool = True) -> None:
            self.fatal_code = code
            self.has_fatal_error = True
            self.fatal_error_retryable = retryable

    class _LocalAdapter:
        async def on_system_wake(self) -> bool:
            events.append("local_should_be_skipped")
            return True

    failed_platforms: dict = {}

    async def _handle_fatal(adapter):
        events.append(f"fatal_routed:{adapter.platform.value}")
        failed_platforms[adapter.platform] = {"attempts": 2, "next_retry": 500.0}

    slack_adapter = _HealthCheckFailAdapter()
    runner = SimpleNamespace(
        config=SimpleNamespace(platforms={Platform.SLACK: PlatformConfig(enabled=True, token="t")}),
        adapters={
            Platform.LOCAL: _LocalAdapter(),
            Platform.API_SERVER: _LocalAdapter(),
            Platform.WEBHOOK: _LocalAdapter(),
            Platform.TELEGRAM: _HealthyAdapter(),
            Platform.SIGNAL: _DegradedForceAdapter(),
            Platform.MATRIX: _NonRetryableFatalAdapter(),
            Platform.SLACK: slack_adapter,
        },
        _profile_adapters={},
        _failed_platforms=failed_platforms,
        _profile_failed_platforms={},
        _handle_adapter_fatal_error=_handle_fatal,
    )

    result = await wake_gateway_runner(runner, now_fn=lambda: 50.0)
    assert set(result["probed"]) == {"telegram", "signal", "matrix", "slack"}
    assert set(result["reconnected"]) == {"signal", "slack"}
    assert "degraded_force_reconnected" in events
    assert "health_checked" in events
    assert "fatal_routed:slack" in events
    assert "healthy_should_not_reconnect" not in events
    assert "fatal_should_not_reconnect" not in events
    assert "local_should_be_skipped" not in events
    assert slack_adapter.fatal_code == "system_wake_reconnect"
    assert failed_platforms[Platform.SLACK]["attempts"] == 0
    assert failed_platforms[Platform.SLACK]["next_retry"] == 0.0
    assert failed_platforms[Platform.SLACK]["retry_now"] is True


@pytest.mark.asyncio
async def test_signal_reconnect_wake_broadcasts_to_multiple_concurrent_sleepers():
    runner = SimpleNamespace()
    started = asyncio.Event()
    waiting = [0]

    async def _sleeper() -> bool:
        waiting[0] += 1
        if waiting[0] == 3:
            started.set()
        return await sleep_or_wake(runner, 300.0)

    tasks = [asyncio.create_task(_sleeper()) for _ in range(3)]
    await asyncio.wait_for(started.wait(), timeout=2.0)
    # Yield once so every sleeper has registered on the current wake event.
    await asyncio.sleep(0)
    signal_reconnect_wake(runner)

    outcomes = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)
    assert outcomes == [True, True, True]


@pytest.mark.asyncio
async def test_wake_breaks_primary_reconnect_watcher_out_of_long_backoff(monkeypatch):
    """End-to-end: _platform_reconnect_watcher parked on a 300s backoff retries immediately on wake."""
    from gateway.run import GatewayRunner
    from tests.gateway.test_platform_reconnect import StubAdapter, _make_runner

    runner = _make_runner()
    connected = asyncio.Event()

    class _RecoveringAdapter(StubAdapter):
        async def connect(self, *, is_reconnect: bool = False) -> bool:
            connected.set()
            runner._running = False
            return True

    monkeypatch.setattr(runner, "_create_adapter", lambda _p, _cfg: _RecoveringAdapter())
    monkeypatch.setattr(runner, "_update_platform_runtime_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_wire_adapter_handlers", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_install_reconnected_adapter", lambda _p, _a: asyncio.sleep(0))
    runner._failed_platforms[Platform.TELEGRAM] = runner._reconnect_queue_entry(
        Platform.TELEGRAM, StubAdapter(), PlatformConfig(enabled=True, token="t"), attempts=5, delay=300.0,
    )

    real_sleep = asyncio.sleep
    initial_done = asyncio.Event()

    async def _skip_initial_delay(delay):
        if delay == 10 and not initial_done.is_set():
            initial_done.set()
            return
        await real_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", _skip_initial_delay)
    watcher = asyncio.create_task(GatewayRunner._platform_reconnect_watcher(runner))
    try:
        await asyncio.wait_for(initial_done.wait(), timeout=2.0)
        # Watcher is now in its 10s idle wait while TELEGRAM has next_retry=+300s.
        await real_sleep(0)
        assert not connected.is_set()
        result = await wake_gateway_runner(runner, now_fn=lambda: 1000.0)
        assert result["backoff_reset"] == ["telegram"]
        await asyncio.wait_for(connected.wait(), timeout=2.0)
        await asyncio.wait_for(watcher, timeout=2.0)
    finally:
        runner._running = False
        if not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_wake_breaks_secondary_reconnect_loop_out_of_300s_backoff(monkeypatch):
    """End-to-end: _run_secondary_profile_reconnect parked on a 300s backoff retries immediately on wake."""
    import gateway.run as gateway_run
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._running = True
    runner._profile_adapters = {}
    runner._profile_failed_platforms = {}
    monkeypatch.setattr(runner, "_update_platform_runtime_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_safe_adapter_disconnect", lambda *_a, **_kw: asyncio.sleep(0))
    monkeypatch.setattr(runner, "_routed_profile_home", lambda _name: None)
    monkeypatch.setattr(runner, "_sync_voice_mode_state_to_adapter", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_redeliver_failed_obligations_for_platform", lambda *_a, **_kw: asyncio.sleep(0))
    monkeypatch.setattr(runner, "_schedule_restart_notice_replay", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_schedule_resume_pending_sessions", lambda *_a, **_kw: None)

    seen_attempts: list[int] = []

    def _backoff(attempt: int) -> int:
        seen_attempts.append(attempt)
        return 300

    monkeypatch.setattr(gateway_run, "_reconnect_backoff", _backoff)
    first_failed = asyncio.Event()
    second_done = asyncio.Event()

    class _RetryAdapter:
        has_fatal_error = True
        fatal_error_retryable = True

    async def _attempt(_profile, _platform, _pred=None):
        if not first_failed.is_set():
            first_failed.set()
            return _RetryAdapter(), False
        second_done.set()
        return _RetryAdapter(), True

    monkeypatch.setattr(runner, "_secondary_reconnect_attempt", _attempt)
    task = asyncio.create_task(runner._run_secondary_profile_reconnect("work", Platform.DISCORD))
    try:
        await asyncio.wait_for(first_failed.wait(), timeout=2.0)
        # Let the loop enter the 300s sleep_or_wake call.
        await asyncio.sleep(0)
        assert seen_attempts == [1]
        assert not second_done.is_set()
        signal_reconnect_wake(runner)
        await asyncio.wait_for(second_done.wait(), timeout=2.0)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        runner._running = False
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
