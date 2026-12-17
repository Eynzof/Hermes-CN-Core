"""Regression for #137: an expired Weixin session must mark the adapter fatal and
stop the poll loop instead of sleeping 10 minutes and retrying forever."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.weixin import adapter as weixin
from plugins.platforms.weixin.adapter import WeixinAdapter


def _make_adapter() -> WeixinAdapter:
    return WeixinAdapter(
        PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )


@pytest.mark.asyncio
async def test_session_expired_marks_adapter_fatal_and_stops(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._running = True
    expired = {"ret": weixin.SESSION_EXPIRED_ERRCODE,
               "errcode": weixin.SESSION_EXPIRED_ERRCODE,
               "errmsg": "session expired"}
    monkeypatch.setattr(weixin, "_get_updates", AsyncMock(return_value=expired))
    sleeps = []

    async def fake_sleep(delay, *a, **kw):
        sleeps.append(delay)

    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)
    notify = AsyncMock()
    adapter._notify_fatal_error = notify

    await asyncio.wait_for(adapter._poll_loop(), timeout=5.0)

    assert adapter.fatal_error_code == "weixin_session_expired"
    assert adapter._running is False
    notify.assert_awaited_once()
    assert 600 not in sleeps