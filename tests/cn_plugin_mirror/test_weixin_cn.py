"""[CN-fork] P-075: Weixin session-expired retries back off from 5 seconds (was a flat 10 minutes).

Migrated from the fork's ``tests/gateway/test_weixin.py::TestWeixinSessionExpiredBackoff`` (Core #137).
"""
from __future__ import annotations

import asyncio

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


def _adapter(weixin):
    # Bypass __init__: Platform("weixin") only resolves once the plugin registered it with the gateway.
    adapter = object.__new__(weixin.WeixinAdapter)
    adapter._poll_session = object()
    adapter._running = True
    adapter._hermes_home = ""
    adapter._account_id = "acc"
    adapter._base_url = weixin.ILINK_BASE_URL
    adapter._token = "test-only"
    return adapter


def _run_poll(monkeypatch, weixin, responses):
    adapter = _adapter(weixin)
    sleeps = []

    async def fake_get_updates(*args, **kwargs):
        if not responses:
            adapter._running = False
            return {"ret": 0, "msgs": []}
        return responses.pop(0)

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
    asyncio.run(adapter._poll_loop())
    return sleeps


def test_expired_session_backs_off_from_seconds_and_resets(monkeypatch):
    weixin = load_mirror_plugin("weixin", "adapter")
    expired = {"ret": weixin.SESSION_EXPIRED_ERRCODE}
    sleeps = _run_poll(monkeypatch, weixin, [dict(expired), dict(expired), {"ret": 0, "msgs": []}, dict(expired)])
    assert sleeps == [5, 10, 5]


def test_expired_session_backoff_is_capped(monkeypatch):
    weixin = load_mirror_plugin("weixin", "adapter")
    sleeps = _run_poll(monkeypatch, weixin, [{"errcode": weixin.SESSION_EXPIRED_ERRCODE} for _ in range(9)])
    assert sleeps == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert max(sleeps) == weixin.SESSION_EXPIRED_MAX_BACKOFF_SECONDS
