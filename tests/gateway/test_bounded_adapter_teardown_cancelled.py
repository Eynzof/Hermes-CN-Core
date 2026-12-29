"""Regression for #266: an adapter-originated ``CancelledError`` during bounded
teardown must be contained, while the runner's own cancellation still propagates.

A Feishu adapter whose ``disconnect()`` raises ``CancelledError`` used to escape
``_bounded_adapter_teardown`` and stall shutdown for the full systemd stop
budget; and Feishu's ``disconnect()`` leaked its executor / app lock / seen-id
persistence whenever a teardown step raised.
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import Platform
from gateway.run import GatewayRunner


@pytest.fixture
def bare_runner():
    return object.__new__(GatewayRunner)


@pytest.mark.asyncio
async def test_teardown_contains_adapter_originated_cancelled_error(bare_runner):
    adapter = Mock()
    adapter.cancel_background_tasks = AsyncMock(return_value=None)

    async def disconnect_raises_cancelled():
        await asyncio.sleep(0)
        raise asyncio.CancelledError()

    adapter.disconnect = disconnect_raises_cancelled

    # Must return normally (not raise) within the wait_for budget.
    await asyncio.wait_for(
        bare_runner._bounded_adapter_teardown(adapter, Platform.FEISHU), timeout=5.0
    )


@pytest.mark.asyncio
async def test_teardown_propagates_runners_own_cancellation(bare_runner):
    adapter = Mock()
    adapter.cancel_background_tasks = AsyncMock(return_value=None)
    started = asyncio.Event()
    hang = asyncio.Event()

    async def disconnect_hangs():
        started.set()
        await hang.wait()

    adapter.disconnect = disconnect_hangs

    task = asyncio.create_task(
        bare_runner._bounded_adapter_teardown(adapter, Platform.FEISHU)
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_feishu_disconnect_releases_resources_when_ws_teardown_raises():
    from plugins.platforms.feishu.adapter import FeishuAdapter

    adapter = object.__new__(FeishuAdapter)
    adapter._running = True
    adapter._ws_supervisor = None
    adapter._ws_client = None
    adapter._ws_thread_loop = None
    adapter._pending_text_batch_tasks = {}
    adapter._pending_media_batch_tasks = {}
    adapter._webhook_runner = None
    adapter._app_lock_identity = None
    adapter._ws_future = None
    adapter._loop = None
    adapter._event_handler = None
    adapter._cancel_pending_tasks = AsyncMock(return_value=None)
    adapter._reset_batch_buffers = Mock()
    adapter._disable_websocket_auto_reconnect = Mock()
    adapter._stop_webhook_server = AsyncMock(return_value=None)
    adapter._teardown_ws_thread = AsyncMock(side_effect=RuntimeError("ws wedge"))
    adapter._shutdown_sdk_executor = Mock()
    adapter._persist_seen_message_ids = Mock()
    adapter._release_app_lock = AsyncMock(return_value=None)
    adapter._mark_disconnected = Mock()

    with pytest.raises(RuntimeError):
        await adapter.disconnect()

    adapter._shutdown_sdk_executor.assert_called_once()
    adapter._persist_seen_message_ids.assert_called_once()
    adapter._release_app_lock.assert_awaited_once()
    adapter._mark_disconnected.assert_called_once()