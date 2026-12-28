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
    monkeypatch.setattr(weixin, "_save_sync_buf", lambda *a, **k: None)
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


# --- [CN-fork] P-213 (A06): honest connecting / retrying / connected / fatal polling state machine --------------


class _FakeSession:
    closed = False

    async def close(self):
        self.closed = True


def _run_poll_with_status(monkeypatch, weixin, outcomes, *, token="wx-secret-token-999"):
    """Drive ``WeixinAdapter._poll_loop()`` across scripted responses/exceptions and record status transitions."""
    adapter = _adapter(weixin)
    adapter._token = token
    adapter._poll_session = _FakeSession()
    events: list[dict] = []
    sleeps: list[float] = []
    notified: list[str] = []
    recycled: list[int] = []

    def fake_status(context, **kwargs):
        events.append({"context": context, **kwargs})

    async def fake_get_updates(*args, **kwargs):
        if not outcomes:
            adapter._running = False
            return {"ret": 0, "msgs": []}
        nxt = outcomes.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    async def fake_sleep(delay):
        # Snapshot whether retrying was already published before sleeping the backoff interval.
        events.append({"context": "_sleep", "delay": delay})
        sleeps.append(delay)

    async def fake_notify():
        notified.append(adapter._fatal_error_code)

    async def fake_recycle():
        recycled.append(1)

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
    monkeypatch.setattr(weixin, "_save_sync_buf", lambda *a, **k: None)
    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
    monkeypatch.setattr(adapter, "_notify_fatal_error", fake_notify, raising=False)
    monkeypatch.setattr(adapter, "_recycle_poll_session", fake_recycle, raising=False)
    monkeypatch.setattr(adapter, "_write_runtime_status_safe", fake_status, raising=False)
    asyncio.run(adapter._poll_loop())
    return adapter, events, sleeps, notified, recycled


def test_connect_stays_connecting_until_first_valid_poll(monkeypatch, tmp_path):
    """P-213 (A06): connect() must not claim connected before the first valid getUpdates response."""
    from gateway.config import PlatformConfig
    from gateway.platform_registry import PlatformEntry, platform_registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    weixin = load_mirror_plugin("weixin", "adapter")
    platform_registry._entries.pop("weixin", None)
    platform_registry.register(PlatformEntry(source="plugin", **weixin.platform_kwargs()))

    status_events: list[dict] = []
    poll_gate = asyncio.Event()
    first_poll_started = asyncio.Event()
    second_poll_started = asyncio.Event()
    poll_count = 0

    async def fake_get_updates(*args, **kwargs):
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            first_poll_started.set()
            await poll_gate.wait()
            return {"ret": 0, "msgs": []}
        second_poll_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
    monkeypatch.setattr(weixin, "_new_session", lambda **kwargs: _FakeSession())
    monkeypatch.setattr(weixin, "check_weixin_requirements", lambda: True)

    async def scenario():
        adapter = weixin.WeixinAdapter(
            PlatformConfig(enabled=True, token="wx-connect-secret", extra={"account_id": "acc-1"})
        )
        monkeypatch.setattr(adapter, "_acquire_platform_lock", lambda *_a, **_k: True)
        monkeypatch.setattr(adapter, "_release_platform_lock", lambda *_a, **_k: None)
        monkeypatch.setattr(adapter, "_wire_plugin_handlers", lambda *_a, **_k: None)
        monkeypatch.setattr(
            adapter, "_write_runtime_status_safe", lambda ctx, **kw: status_events.append({"context": ctx, **kw})
        )

        ok = await adapter.connect()
        assert ok is True
        await asyncio.wait_for(first_poll_started.wait(), timeout=2.0)

        # Before the first valid poll completes (0 failures), status is connecting (never connected or retrying)
        # with connect_pending=True and send_path_degraded=False so GatewayRunner keeps "connecting".
        assert [e["platform_state"] for e in status_events] == ["connecting"]
        assert adapter.connect_pending is True
        assert adapter.send_path_degraded is False

        poll_gate.set()
        await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)

        assert status_events[-1]["platform_state"] == "connected"
        assert status_events[-1]["error_code"] is None
        assert status_events[-1]["error_message"] is None
        assert adapter.connect_pending is False
        assert adapter.send_path_degraded is False

        await adapter.disconnect()
        assert status_events[-1]["platform_state"] == "disconnected"

    asyncio.run(scenario())


def test_consecutive_network_errors_enter_retrying_sanitized_and_recover(monkeypatch):
    """P-213 (A06): 3 consecutive poll errors publish retrying (without leaking token/proxy creds) then recover."""
    weixin = load_mirror_plugin("weixin", "adapter")
    secret = "wx-super-secret-token-12345"
    outcomes = [
        ConnectionRefusedError(f"connect failed Bearer {secret}"),
        ConnectionRefusedError(f"proxy http://alice:topsecret@127.0.0.1:7890 token={secret}"),
        ConnectionRefusedError(f"refused with {secret} and http://bob:hunter2@127.0.0.1:7890"),
        {"ret": 0, "msgs": []},
    ]
    adapter, events, sleeps, notified, recycled = _run_poll_with_status(monkeypatch, weixin, outcomes, token=secret)

    assert notified == []
    assert sleeps == [weixin.RETRY_DELAY_SECONDS, weixin.RETRY_DELAY_SECONDS, weixin.BACKOFF_DELAY_SECONDS]
    assert recycled == [1]

    state_events = [e for e in events if e["context"] != "_sleep"]
    assert [e["platform_state"] for e in state_events] == ["retrying", "connected"]

    # Retrying must be published BEFORE sleeping the 30s backoff delay.
    retrying_idx = next(i for i, e in enumerate(events) if e.get("platform_state") == "retrying")
    backoff_sleep_idx = next(
        i for i, e in enumerate(events) if e["context"] == "_sleep" and e["delay"] == weixin.BACKOFF_DELAY_SECONDS
    )
    assert retrying_idx < backoff_sleep_idx

    retrying_ev = state_events[0]
    assert retrying_ev["error_code"] == "weixin_poll_error"
    assert retrying_ev["error_message"]
    assert secret not in retrying_ev["error_message"]
    assert "hunter2" not in retrying_ev["error_message"]

    recovered_ev = state_events[1]
    assert recovered_ev["error_code"] is None
    assert recovered_ev["error_message"] is None
    assert adapter.send_path_degraded is False


def test_consecutive_nonzero_ret_enters_retrying_and_recovers(monkeypatch):
    """P-213 (A06): consecutive non-expired ret/errcode failures after connect publish retrying and later recover."""
    weixin = load_mirror_plugin("weixin", "adapter")
    secret = "wx-ret-secret-777"
    outcomes = [
        {"ret": 0, "msgs": []},
        {"ret": -1, "errcode": 500, "errmsg": f"backend error token={secret}"},
        {"ret": -1, "errcode": 500, "errmsg": f"backend error token={secret}"},
        {"ret": -1, "errcode": 500, "errmsg": f"backend error Bearer {secret}"},
        {"ret": 0, "msgs": []},
    ]
    adapter, events, sleeps, notified, _recycled = _run_poll_with_status(monkeypatch, weixin, outcomes, token=secret)

    assert notified == []
    assert sleeps == [weixin.RETRY_DELAY_SECONDS, weixin.RETRY_DELAY_SECONDS, weixin.BACKOFF_DELAY_SECONDS]
    state_events = [e for e in events if e["context"] != "_sleep"]
    assert [e["platform_state"] for e in state_events] == ["connected", "retrying", "connected"]
    assert state_events[1]["error_code"] == "weixin_poll_error"
    assert "ret=-1" in state_events[1]["error_message"]
    assert secret not in state_events[1]["error_message"]
    assert adapter.send_path_degraded is False


def test_normal_empty_long_polls_and_timeout_stay_connected(monkeypatch):
    """P-213 (A06): normal idle empty long-poll replies (including _get_updates TimeoutError) never trigger retrying."""
    weixin = load_mirror_plugin("weixin", "adapter")

    # Verify _get_updates itself turns idle TimeoutError into a valid empty ret=0 reply.
    async def timeout_api_post(*args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(weixin, "_api_post", timeout_api_post)
    idle_resp = asyncio.run(
        weixin._get_updates(object(), base_url=weixin.ILINK_BASE_URL, token="t", sync_buf="buf1", timeout_ms=100)
    )
    assert idle_resp == {"ret": 0, "msgs": [], "get_updates_buf": "buf1"}

    outcomes = [{"ret": 0, "msgs": []}, idle_resp, {"ret": 0, "msgs": []}, {"ret": 0, "msgs": []}]
    adapter, events, sleeps, notified, _recycled = _run_poll_with_status(monkeypatch, weixin, outcomes)

    assert sleeps == []
    assert notified == []
    state_events = [e for e in events if e["context"] != "_sleep"]
    # First valid response transitions to connected; subsequent empty polls stay connected without flapping.
    assert [e["platform_state"] for e in state_events] == ["connected"]
    assert adapter.send_path_degraded is False


def test_expired_session_after_connected_still_marks_fatal_and_stops(monkeypatch):
    """P-213 (A06): -14 session expiry after being connected keeps the retryable fatal contract."""
    weixin = load_mirror_plugin("weixin", "adapter")
    outcomes = [
        {"ret": 0, "msgs": []},
        {"ret": weixin.SESSION_EXPIRED_ERRCODE, "errmsg": "session expired"},
        {"ret": 0, "msgs": []},
    ]
    adapter, events, sleeps, notified, _recycled = _run_poll_with_status(monkeypatch, weixin, outcomes)

    assert sleeps == []
    assert notified == ["weixin_session_expired"]
    assert adapter._running is False
    assert adapter._fatal_error_code == "weixin_session_expired"
    assert adapter._fatal_error_retryable is True
    state_events = [e for e in events if e["context"] != "_sleep"]
    assert [e["platform_state"] for e in state_events] == ["connected", "fatal"]


# --- [CN-fork] P-213 R2 (P1-1 / P1-2): connect-timeout, malformed payload, zero-leak redaction ------------------


def test_connection_timeout_does_not_mark_connected_and_transitions_to_retrying(monkeypatch):
    """P-213 R2 (P1-1): aiohttp.ConnectionTimeoutError / ServerTimeoutError must fail and enter retrying, never connected."""
    import aiohttp
    import pytest

    weixin = load_mirror_plugin("weixin", "adapter")

    async def connect_timeout_post(*args, **kwargs):
        raise aiohttp.ConnectionTimeoutError("connect to ilink timed out")

    monkeypatch.setattr(weixin, "_api_post", connect_timeout_post)
    with pytest.raises(aiohttp.ConnectionTimeoutError):
        asyncio.run(
            weixin._get_updates(object(), base_url=weixin.ILINK_BASE_URL, token="t", sync_buf="b", timeout_ms=100)
        )

    async def server_timeout_post(*args, **kwargs):
        raise aiohttp.ServerTimeoutError("server connect timed out")

    monkeypatch.setattr(weixin, "_api_post", server_timeout_post)
    with pytest.raises(aiohttp.ServerTimeoutError):
        asyncio.run(
            weixin._get_updates(object(), base_url=weixin.ILINK_BASE_URL, token="t", sync_buf="b", timeout_ms=100)
        )

    # Drive real _get_updates inside _poll_loop across 3 consecutive connect timeouts.
    adapter = _adapter(weixin)
    adapter._poll_session = _FakeSession()
    events: list[dict] = []
    sleeps: list[float] = []
    calls = 0

    async def scripted_api_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise aiohttp.ConnectionTimeoutError("connect timed out")
        adapter._running = False
        return {"ret": 0, "msgs": []}

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def fake_recycle():
        return None

    monkeypatch.setattr(weixin, "_api_post", scripted_api_post)
    monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
    monkeypatch.setattr(weixin, "_save_sync_buf", lambda *a, **k: None)
    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
    monkeypatch.setattr(adapter, "_recycle_poll_session", fake_recycle, raising=False)
    monkeypatch.setattr(
        adapter, "_write_runtime_status_safe", lambda ctx, **kw: events.append({"context": ctx, **kw}), raising=False
    )

    asyncio.run(adapter._poll_loop())
    assert [e["platform_state"] for e in events] == ["retrying"]
    assert events[0]["error_code"] == "weixin_poll_error"
    assert sleeps == [weixin.RETRY_DELAY_SECONDS, weixin.RETRY_DELAY_SECONDS, weixin.BACKOFF_DELAY_SECONDS]
    assert adapter.send_path_degraded is True


def test_malformed_poll_response_does_not_reset_streak_or_mark_connected(monkeypatch):
    """P-213 R2 (P1-1): malformed msgs / non-dict response / bool ret must count as failure without clearing streak."""
    weixin = load_mirror_plugin("weixin", "adapter")
    outcomes = [
        ConnectionRefusedError("down-1"),
        ConnectionRefusedError("down-2"),
        {"ret": 0, "msgs": 1},
        ["unexpected-list"],
        {"ret": False, "msgs": []},
        {"ret": 0, "msgs": []},
    ]
    adapter, events, sleeps, notified, _recycled = _run_poll_with_status(monkeypatch, weixin, outcomes)

    assert notified == []
    # 3rd iteration ({"ret": 0, "msgs": 1}) must complete the 3-failure streak (30s backoff) and publish retrying.
    assert sleeps[:3] == [weixin.RETRY_DELAY_SECONDS, weixin.RETRY_DELAY_SECONDS, weixin.BACKOFF_DELAY_SECONDS]
    state_events = [e for e in events if e["context"] != "_sleep"]
    assert [e["platform_state"] for e in state_events] == ["retrying", "connected"]
    assert state_events[0]["error_code"] == "weixin_poll_error"


def test_502_truncated_token_socks5_and_string_errcode_never_leak_to_status_or_logs(monkeypatch, caplog):
    """P-213 R2 (P1-2): 502 half-truncated token, SOCKS5 credentials, and string errcode never leak into status or logs."""
    import logging

    weixin = load_mirror_plugin("weixin", "adapter")
    secret = "wx_tok_0123456789abcdef_ABCDEF0123456789_secret_tail_9988776655"
    # Place token across the 200-byte boundary so naive raw[:200] slices right through the middle of secret.
    body_with_half_token = ("X" * 165) + secret[:44] + " trailing-html"

    class _FakeResp:
        ok = False
        status = 502

        async def text(self):
            return body_with_half_token

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeHttpSession:
        closed = False

        def post(self, *args, **kwargs):
            return _FakeResp()

        async def close(self):
            self.closed = True

    # 1) Direct _api_post HTTP 502 must sanitize BEFORE truncating so no 12+ char secret slice survives in exception.
    err_seen = None
    try:
        asyncio.run(
            weixin._api_post(
                _FakeHttpSession(),
                base_url=weixin.ILINK_BASE_URL,
                endpoint=weixin.EP_GET_UPDATES,
                payload={"get_updates_buf": ""},
                token=secret,
                timeout_ms=1000,
            )
        )
    except Exception as exc:
        err_seen = exc
    assert err_seen is not None
    assert secret[:12] not in str(err_seen)
    assert secret[12:24] not in str(err_seen)

    # 2) Drive _poll_loop with: 3x HTTP 502 (half-token), 3x SOCKS5 error, 3x spoofed string errcode/errmsg.
    socks_url = "socks5://wxuser:socks5pass99@127.0.0.1:1080"
    monkeypatch.setenv("HTTPS_PROXY", socks_url)
    outcomes = [
        err_seen,
        err_seen,
        err_seen,
        OSError(f"proxy connect failed via {socks_url} with {secret[:36]}"),
        OSError(f"proxy connect failed via {socks_url} with {secret[:36]}"),
        OSError(f"proxy connect failed via {socks_url} with {secret[:36]}"),
        {"ret": "raw-ret-secret-111", "errcode": f"fake-err-{secret[:32]}", "errmsg": f"raw-body-{secret[:36]}"},
        {"ret": "raw-ret-secret-111", "errcode": f"fake-err-{secret[:32]}", "errmsg": f"raw-body-{secret[:36]}"},
        {"ret": "raw-ret-secret-111", "errcode": f"fake-err-{secret[:32]}", "errmsg": f"raw-body-{secret[:36]}"},
    ]
    with caplog.at_level(logging.WARNING):
        _adapter_inst, events, _sleeps, _notified, _recycled = _run_poll_with_status(
            monkeypatch, weixin, outcomes, token=secret
        )

    retrying_msgs = [e["error_message"] for e in events if e.get("platform_state") == "retrying"]
    assert len(retrying_msgs) == 3
    assert "HTTP 502" in retrying_msgs[0]

    combined = "\n".join(retrying_msgs) + "\n" + caplog.text
    for forbidden in (
        secret,
        secret[:12],
        secret[12:24],
        secret[24:36],
        "XXXX",
        "trailing-html",
        "socks5pass99",
        "wxuser",
        "raw-ret-secret-111",
        "fake-err-",
        "raw-body-",
    ):
        assert forbidden not in combined, f"leaked {forbidden!r} in status/logs: {combined!r}"

