"""[CN-fork] P-246. An expired login requires the user, even if the plugin requests a retry."""

from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.run_wake import wake_gateway_runner
from tests.gateway.test_platform_reconnect import StubAdapter


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    adapter = StubAdapter()
    runner = GatewayRunner(GatewayConfig(
        platforms={adapter.platform: adapter.config}, sessions_dir=tmp_path / "sessions",
        on_all_adapters_down="stay_alive",
    ))
    runner._running = True
    runner._ensure_reconnect_watcher_running = Mock()
    runner._update_platform_runtime_status = Mock()
    runner._update_runtime_status = Mock()
    runner.stop = AsyncMock()
    return runner, adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["weixin_session_expired", "session_expired", "auth_expired", "custom_session_expired"])
async def test_last_expired_adapter_parks_without_retry_or_desktop_exit(desktop, code):
    runner, adapter = desktop
    runner.adapters[adapter.platform] = adapter
    adapter._set_fatal_error(code, "Please sign in again", retryable=True)

    await runner._handle_adapter_fatal_error(adapter)

    assert not runner.adapters and not runner._failed_platforms
    runner._update_platform_runtime_status.assert_called_once_with(
        adapter.platform.value, platform_state="fatal", error_code=code, error_message="Please sign in again")
    runner._ensure_reconnect_watcher_running.assert_not_called()
    runner._update_runtime_status.assert_called_once_with("degraded")
    runner.stop.assert_not_awaited()
    assert runner._running and not runner._shutdown_event.is_set()


@pytest.mark.asyncio
async def test_network_failure_still_retries_on_desktop(desktop):
    runner, adapter = desktop
    runner.adapters[adapter.platform] = adapter
    adapter._set_fatal_error("network_error", "Connection timed out", retryable=True)

    await runner._handle_adapter_fatal_error(adapter)

    assert runner._failed_platforms[adapter.platform]["predecessor"] is adapter
    assert runner._update_platform_runtime_status.call_args.kwargs["platform_state"] == "retrying"
    runner._ensure_reconnect_watcher_running.assert_called_once()
    runner.stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_login_cannot_be_requeued_by_exception_backstop(desktop):
    runner, adapter = desktop
    adapter._set_fatal_error("weixin_session_expired", "Scan again", retryable=True)
    runner._handle_adapter_fatal_error_impl = AsyncMock(side_effect=RuntimeError("handler failed"))

    await runner._handle_adapter_fatal_error(adapter)

    assert not runner._failed_platforms
    runner._ensure_reconnect_watcher_running.assert_not_called()
    runner.stop.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["watcher", "install", "raise"])
async def test_reconnect_drops_expired_candidate(desktop, path):
    runner, adapter = desktop
    platform = adapter.platform
    runner._failed_platforms[platform] = {"config": adapter.config, "attempts": 1, "next_retry": 0.0}
    adapter._set_fatal_error("weixin_session_expired", "Scan again", retryable=True)
    adapter.disconnect = AsyncMock()
    if path == "install":
        await runner._install_reconnected_adapter(platform, adapter)
    else:
        runner._create_adapter_off_loop_deps = AsyncMock(return_value=adapter)
        adapter.connect = AsyncMock(return_value=False, side_effect=OSError("poll closed") if path == "raise" else None)
        await runner._reconnect_failed_platform(platform, now=1.0)
        adapter.connect.assert_awaited_once()

    assert not runner.adapters and not runner._failed_platforms
    adapter.disconnect.assert_awaited_once()
    assert runner._update_platform_runtime_status.call_args.kwargs["platform_state"] == "fatal"


@pytest.mark.asyncio
async def test_expired_secondary_profile_and_wake_do_not_restart_polling(desktop):
    runner, adapter = desktop
    platform = adapter.platform
    runner._profile_adapters = {"work": {platform: adapter}}
    runner._routed_profile_home = lambda name: runner.config.sessions_dir.parent
    adapter._set_fatal_error("weixin_session_expired", "Scan again", retryable=True)
    adapter.force_reconnect = AsyncMock()
    runner._run_secondary_profile_reconnect = AsyncMock()

    await wake_gateway_runner(runner)
    adapter.force_reconnect.assert_not_awaited()
    await runner._handle_profile_adapter_fatal_error("work", platform, adapter)

    assert not runner._profile_adapters["work"] and not runner._profile_failed_platforms
    assert runner._end_secondary_reconnect("work", platform, adapter, adapter, False)
    runner._schedule_secondary_profile_startup_reconnect("work", platform, adapter)
    assert not runner._startup_secondary_retry_queued


@pytest.mark.asyncio
async def test_late_expiry_removes_only_its_own_retry(desktop):
    runner, adapter = desktop
    platform = adapter.platform
    adapter._set_fatal_error("network_error", "Connection lost", retryable=True)
    assert runner._queue_retryable_fatal_platform(adapter)
    adapter._set_fatal_error("weixin_session_expired", "Scan again", retryable=True)
    await runner._handle_adapter_fatal_error(adapter)
    assert platform not in runner._failed_platforms
    replacement = StubAdapter()
    assert runner._queue_retryable_fatal_platform(replacement)
    assert not runner._queue_retryable_fatal_platform(adapter)
    assert runner._failed_platforms[platform]["predecessor"] is replacement
