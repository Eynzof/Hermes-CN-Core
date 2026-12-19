"""[CN-fork] P-134 (#266): ``_bounded_adapter_teardown`` contains a ``CancelledError`` the adapter
raises, while the shutdown task's own cancellation still propagates.

A Feishu adapter whose ``disconnect()`` raised ``CancelledError`` escaped the teardown, and stopping
or restarting the gateway waited for the watchdog (ported from dev-fix ``34b3c92c800``).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.run import GatewayRunner

_FEISHU = SimpleNamespace(value="feishu")


def _runner():
    return object.__new__(GatewayRunner)


def _adapter(disconnect):
    adapter = Mock()
    adapter.cancel_background_tasks = AsyncMock(return_value=None)
    adapter.disconnect = disconnect
    return adapter


@pytest.mark.asyncio
async def test_teardown_contains_a_cancelled_error_raised_by_disconnect():
    async def disconnect_raises_cancelled():
        await asyncio.sleep(0)
        raise asyncio.CancelledError()

    await asyncio.wait_for(_runner()._bounded_adapter_teardown(_adapter(disconnect_raises_cancelled), _FEISHU), 5.0)


@pytest.mark.asyncio
async def test_teardown_contains_a_cancelled_error_raised_by_cancel_background_tasks():
    disconnected = []

    async def disconnect():
        disconnected.append(True)

    adapter = _adapter(disconnect)
    adapter.cancel_background_tasks = AsyncMock(side_effect=asyncio.CancelledError())
    await asyncio.wait_for(_runner()._bounded_adapter_teardown(adapter, _FEISHU), 5.0)
    assert disconnected == [True]  # the disconnect step still ran


@pytest.mark.asyncio
async def test_teardown_propagates_its_own_cancellation():
    started, hang = asyncio.Event(), asyncio.Event()

    async def disconnect_hangs():
        started.set()
        await hang.wait()

    task = asyncio.create_task(_runner()._bounded_adapter_teardown(_adapter(disconnect_hangs), _FEISHU))
    await asyncio.wait_for(started.wait(), 5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
