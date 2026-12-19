"""[CN-fork] Weixin session expiry (was P-075, removed in the v1.0.3 sync).

cn.3 backed the poll loop off from 5 seconds instead of a flat 10 minutes. weixin 2.0.2 replaces that:
an expired session (errcode -14) marks the adapter with a retryable fatal error and stops polling, so
no retry storm and no 10-minute silence; the gateway reports it and the user re-scans the QR code.
These pin the 2.0.2 behaviour the patch was dropped for.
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
    sleeps, notified, polls = [], [], []

    async def fake_get_updates(*args, **kwargs):
        polls.append(1)
        if not responses:
            adapter._running = False
            return {"ret": 0, "msgs": []}
        return responses.pop(0)

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def fake_notify():
        notified.append(adapter._fatal_error_code)

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
    monkeypatch.setattr(adapter, "_notify_fatal_error", fake_notify, raising=False)
    # The bare adapter has no ``platform`` for the runtime status file; the status write is not under test.
    monkeypatch.setattr(adapter, "_write_runtime_status_safe", lambda *a, **k: None, raising=False)
    asyncio.run(adapter._poll_loop())
    return adapter, sleeps, notified, polls


def test_expired_session_stops_polling_with_a_retryable_fatal_error(monkeypatch):
    weixin = load_mirror_plugin("weixin", "adapter")
    adapter, sleeps, notified, polls = _run_poll(
        monkeypatch, weixin, [{"ret": weixin.SESSION_EXPIRED_ERRCODE}, {"ret": 0, "msgs": []}])
    assert len(polls) == 1  # no further getUpdates after the expiry
    assert sleeps == []  # neither a backoff ladder nor the old flat 10 minutes
    assert adapter._running is False
    assert adapter._fatal_error_code == "weixin_session_expired" and adapter._fatal_error_retryable is True
    assert notified == ["weixin_session_expired"]


def test_expired_session_reported_through_errcode_too(monkeypatch):
    weixin = load_mirror_plugin("weixin", "adapter")
    adapter, sleeps, _notified, polls = _run_poll(
        monkeypatch, weixin, [{"errcode": weixin.SESSION_EXPIRED_ERRCODE} for _ in range(3)])
    assert len(polls) == 1 and sleeps == []
    assert adapter._fatal_error_code == "weixin_session_expired"


def _upload_url_payload(monkeypatch, weixin, **extra):
    from unittest.mock import AsyncMock

    post = AsyncMock(return_value={"upload_param": "p"})
    monkeypatch.setattr(weixin, "_api_post", post)
    asyncio.run(weixin._get_upload_url(
        None, base_url="https://x", token="t", to_user_id="u", media_type=1, filekey="k", rawsize=1,
        rawfilemd5="m", filesize=16, aeskey_hex="a", **extra))
    assert post.await_args is not None
    return post.await_args.kwargs["payload"]


def test_get_upload_url_carries_the_context_token(monkeypatch):
    """[CN-fork] P-135 (#130): getUploadUrl is bound to the conversation like sendMessage."""
    weixin = load_mirror_plugin("weixin", "adapter")
    assert _upload_url_payload(monkeypatch, weixin, context_token="CTX")["context_token"] == "CTX"
    assert "context_token" not in _upload_url_payload(monkeypatch, weixin)

