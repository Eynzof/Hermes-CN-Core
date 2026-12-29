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


# --- [CN-fork] P-213 R3 (P1-1 / P1-2 / P2-1): short poll timeout connect stall, 200 error envelope, bounded int codes


def test_short_longpolling_timeout_stalled_connect_stays_retrying_and_idle_read_succeeds(monkeypatch):
    """P-213 R3 (P1-1): when longpolling_timeout_ms < connect timeout, a connect stall before request send must fail
    (never clearing retrying), whereas a post-send idle read timeout still returns empty ret=0."""
    import aiohttp
    import pytest

    weixin = load_mirror_plugin("weixin", "adapter")

    async def _run_real_transport_checks():
        # 1) Stalled TCP connect under a short timeout_ms (80ms < 10s POLL_CONNECT_TIMEOUT_SECONDS) must fail.
        stall_forever = asyncio.Event()

        class _StallingConnector(aiohttp.TCPConnector):
            async def _create_connection(self, req, traces, timeout):
                await stall_forever.wait()
                return await super()._create_connection(req, traces, timeout)

        monkeypatch.setattr(weixin, "_make_ssl_connector", lambda: _StallingConnector())
        stalled_session = weixin._new_poll_session()
        try:
            with pytest.raises(aiohttp.ConnectionTimeoutError):
                await weixin._get_updates(
                    stalled_session,
                    base_url="http://127.0.0.1:9",
                    token="tok",
                    sync_buf="buf-stall",
                    timeout_ms=80,
                )
        finally:
            await stalled_session.close()

        # 2) Established connection that receives request headers and holds response open (idle long-poll) -> ret=0.
        hold_open = asyncio.Event()

        async def _hold_handler(reader, writer):
            await reader.read(4096)
            await hold_open.wait()
            writer.close()

        srv = await asyncio.start_server(_hold_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        monkeypatch.setattr(weixin, "_make_ssl_connector", lambda: None)
        idle_session = weixin._new_poll_session()
        try:
            idle_resp = await weixin._get_updates(
                idle_session,
                base_url=f"http://127.0.0.1:{port}",
                token="tok",
                sync_buf="buf-idle",
                timeout_ms=2000,
            )
            assert idle_resp == {"ret": 0, "msgs": [], "get_updates_buf": "buf-idle"}
        finally:
            hold_open.set()
            await idle_session.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run_real_transport_checks())

    # 3) End-to-end _poll_loop: server lowers longpolling_timeout_ms to 5000ms, 3 failures enter retrying,
    #    then connect stalls before request headers are sent -> must stay retrying (never flip back to connected).
    async def _run_poll_loop_5000ms_scenario():
        stall_forever = asyncio.Event()

        class _StallingConnector(aiohttp.TCPConnector):
            async def _create_connection(self, req, traces, timeout):
                await stall_forever.wait()
                return await super()._create_connection(req, traces, timeout)

        monkeypatch.setattr(weixin, "_make_ssl_connector", lambda: _StallingConnector())
        adapter = _adapter(weixin)
        adapter._poll_session = weixin._new_poll_session()
        events: list[dict] = []
        sleeps: list[float] = []
        seen_timeouts: list[float] = []
        real_api_post = weixin._api_post
        real_wait_for = asyncio.wait_for
        step = 0

        async def _scripted_api_post(session, **kwargs):
            nonlocal step
            step += 1
            if step == 1:
                return {"ret": 0, "msgs": [], "longpolling_timeout_ms": 5000}
            if step <= 4:
                raise ConnectionRefusedError("down")
            if step <= 7:
                # Hit real _api_post -> StallingConnector with timeout_ms=5000; fast-timeout wait_for while recording 5.0s.
                return await real_api_post(session, **kwargs)
            adapter._running = False
            raise asyncio.CancelledError()

        async def _fast_wait_for(coro, timeout):
            seen_timeouts.append(timeout)
            return await real_wait_for(coro, timeout=0.05)

        async def _fake_sleep(delay):
            sleeps.append(delay)

        async def _fake_recycle():
            return None

        monkeypatch.setattr(weixin, "_api_post", _scripted_api_post)
        monkeypatch.setattr(weixin.asyncio, "wait_for", _fast_wait_for)
        monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
        monkeypatch.setattr(weixin, "_save_sync_buf", lambda *a, **k: None)
        monkeypatch.setattr(weixin.asyncio, "sleep", _fake_sleep)
        monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
        monkeypatch.setattr(adapter, "_recycle_poll_session", _fake_recycle, raising=False)
        monkeypatch.setattr(
            adapter, "_write_runtime_status_safe", lambda ctx, **kw: events.append({"context": ctx, **kw}), raising=False
        )
        try:
            await adapter._poll_loop()
        finally:
            await adapter._poll_session.close()

        assert seen_timeouts == [5.0, 5.0, 5.0]
        assert [e["platform_state"] for e in events] == ["connected", "retrying", "retrying"]
        assert adapter.send_path_degraded is True
        assert sleeps == [
            weixin.RETRY_DELAY_SECONDS,
            weixin.RETRY_DELAY_SECONDS,
            weixin.BACKOFF_DELAY_SECONDS,
            weixin.RETRY_DELAY_SECONDS,
            weixin.RETRY_DELAY_SECONDS,
            weixin.BACKOFF_DELAY_SECONDS,
        ]

    asyncio.run(_run_poll_loop_5000ms_scenario())


def test_http_200_generic_error_json_never_marks_connected_or_clears_retrying(monkeypatch):
    """P-213 R3 (P1-2): HTTP 200 generic error JSON lacking iLink success envelope must count as poll failure."""
    weixin = load_mirror_plugin("weixin", "adapter")
    outcomes = [
        {"error": "upstream unavailable"},
        {"error": "upstream unavailable"},
        {"error": "upstream unavailable"},
        {},
        {"error": "bad gateway", "msgs": []},
        {"error": "still down"},
    ]
    adapter, events, sleeps, notified, _recycled = _run_poll_with_status(monkeypatch, weixin, outcomes)

    assert notified == []
    state_events = [e for e in events if e["context"] != "_sleep"]
    assert [e["platform_state"] for e in state_events] == ["retrying", "retrying"]
    assert all(e["platform_state"] != "connected" for e in state_events)
    assert adapter.send_path_degraded is True
    assert sleeps == [
        weixin.RETRY_DELAY_SECONDS,
        weixin.RETRY_DELAY_SECONDS,
        weixin.BACKOFF_DELAY_SECONDS,
        weixin.RETRY_DELAY_SECONDS,
        weixin.RETRY_DELAY_SECONDS,
        weixin.BACKOFF_DELAY_SECONDS,
    ]


def test_huge_numeric_ret_or_errcode_is_bounded_and_never_echoes_numeric_token(monkeypatch, caplog):
    """P-213 R3 (P2-1): out-of-range integer ret/errcode (e.g. 24-digit numeric token) maps to invalid_error_code."""
    import logging

    weixin = load_mirror_plugin("weixin", "adapter")
    numeric_token = "987654321098765432109876"
    short_numeric_token = "424242"
    outcomes = [
        {"ret": 0, "errcode": int(numeric_token)},
        {"ret": int(numeric_token), "errcode": 0},
        {"ret": 0, "errcode": int(numeric_token)},
    ]
    with caplog.at_level(logging.WARNING):
        _adapter_inst, events, _sleeps, _notified, _recycled = _run_poll_with_status(
            monkeypatch, weixin, outcomes, token=numeric_token
        )

    retrying = [e for e in events if e.get("platform_state") == "retrying"]
    assert len(retrying) == 1
    assert "invalid_error_code" in retrying[0]["error_message"]
    combined = retrying[0]["error_message"] + "\n" + caplog.text
    assert numeric_token not in combined

    # Even an in-range integer matching a purely numeric token must be sanitized before logging/status.
    caplog.clear()
    outcomes_short = [
        {"ret": 0, "errcode": int(short_numeric_token)},
        {"ret": 0, "errcode": int(short_numeric_token)},
        {"ret": 0, "errcode": int(short_numeric_token)},
    ]
    with caplog.at_level(logging.WARNING):
        _adapter_inst2, events2, _s2, _n2, _r2 = _run_poll_with_status(
            monkeypatch, weixin, outcomes_short, token=short_numeric_token
        )
    retrying2 = [e for e in events2 if e.get("platform_state") == "retrying"]
    assert len(retrying2) == 1
    assert short_numeric_token not in (retrying2[0]["error_message"] + "\n" + caplog.text)


# --- [CN-fork] P-213 R4 (P1-1 / P1-2): redirect-hop stall & post-headers partial-body timeout -------------------


def test_redirect_hop_connect_stall_does_not_inherit_request_sent_or_mark_connected(monkeypatch):
    """P-213 R4 (P1-1): 307 redirect whose next hop stalls in connect/TLS must fail, never fold into ret=0."""
    import aiohttp
    import pytest

    weixin = load_mirror_plugin("weixin", "adapter")

    async def _run():
        stall_forever = asyncio.Event()
        redirect_seen = asyncio.Event()

        async def _redirect_handler(reader, writer):
            await reader.read(4096)
            writer.write(
                b"HTTP/1.1 307 Temporary Redirect\r\n"
                b"Location: http://stalled-hop.invalid/ilink/bot/getupdates\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            writer.close()

        srv = await asyncio.start_server(_redirect_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]

        class _RedirectStallConnector(aiohttp.TCPConnector):
            async def _create_connection(self, req, traces, timeout):
                if req.url.host == "stalled-hop.invalid":
                    redirect_seen.set()
                    await stall_forever.wait()
                return await super()._create_connection(req, traces, timeout)

        monkeypatch.setattr(weixin, "_make_ssl_connector", lambda: _RedirectStallConnector())
        session = weixin._new_poll_session()
        try:
            with pytest.raises(aiohttp.ConnectionTimeoutError):
                await weixin._get_updates(
                    session,
                    base_url=f"http://127.0.0.1:{port}",
                    token="tok",
                    sync_buf="buf-redir",
                    timeout_ms=2000,
                )
            assert redirect_seen.is_set()
        finally:
            await session.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())


def test_partial_body_timeout_on_502_and_200_never_counts_as_idle_long_poll(monkeypatch):
    """P-213 R4 (P1-2): once response headers arrive, a stalled partial body (502 or 200) must fail, never ret=0."""
    import aiohttp
    import pytest

    weixin = load_mirror_plugin("weixin", "adapter")

    async def _run():
        # A process-wide 80 ms wait_for cap can expire before loopback headers
        # arrive on a busy runner, exercising idle long polling instead of a stalled body.
        timeout_ms = 2000
        hold_body = asyncio.Event()
        mode = {"status": 502}

        async def _partial_body_handler(reader, writer):
            await reader.read(4096)
            if mode["status"] == 502:
                writer.write(
                    b"HTTP/1.1 502 Bad Gateway\r\n"
                    b"Content-Length: 123\r\n\r\n"
                    b"14-bytes-only!"
                )
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 123\r\n\r\n"
                    b'{"ret":0,"msgs'
                )
            await writer.drain()
            await hold_body.wait()
            writer.close()

        srv = await asyncio.start_server(_partial_body_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        monkeypatch.setattr(weixin, "_make_ssl_connector", lambda: None)
        session = weixin._new_poll_session()
        try:
            # 1) 502 partial body stalled past timeout_ms -> must raise (HTTP 502 or ServerTimeoutError), never ret=0.
            mode["status"] = 502
            with pytest.raises((weixin._ILinkHTTPError, aiohttp.ServerTimeoutError)):
                await weixin._get_updates(
                    session,
                    base_url=f"http://127.0.0.1:{port}",
                    token="tok",
                    sync_buf="buf-502",
                    timeout_ms=timeout_ms,
                )

            # 2) 200 partial body stalled past timeout_ms -> must raise ServerTimeoutError, never ret=0.
            mode["status"] = 200
            with pytest.raises(aiohttp.ServerTimeoutError):
                await weixin._get_updates(
                    session,
                    base_url=f"http://127.0.0.1:{port}",
                    token="tok",
                    sync_buf="buf-200",
                    timeout_ms=timeout_ms,
                )

            # 3) End-to-end _poll_loop already in retrying: 502 partial body stalls -> stays retrying, never connected.
            mode["status"] = 502
            adapter = _adapter(weixin)
            adapter._base_url = f"http://127.0.0.1:{port}"
            adapter._poll_session = session
            events: list[dict] = []
            sleeps: list[float] = []
            real_api_post = weixin._api_post
            step = 0

            async def _scripted_api_post(sess, **kwargs):
                nonlocal step
                step += 1
                if step <= 3:
                    raise ConnectionRefusedError("down")
                if step <= 6:
                    kwargs["timeout_ms"] = timeout_ms
                    return await real_api_post(sess, **kwargs)
                adapter._running = False
                raise asyncio.CancelledError()

            async def _fake_sleep(delay):
                sleeps.append(delay)

            async def _fake_recycle():
                return None

            monkeypatch.setattr(weixin, "_api_post", _scripted_api_post)
            monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
            monkeypatch.setattr(weixin, "_save_sync_buf", lambda *a, **k: None)
            monkeypatch.setattr(weixin.asyncio, "sleep", _fake_sleep)
            monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
            monkeypatch.setattr(adapter, "_recycle_poll_session", _fake_recycle, raising=False)
            monkeypatch.setattr(
                adapter,
                "_write_runtime_status_safe",
                lambda ctx, **kw: events.append({"context": ctx, **kw}),
                raising=False,
            )
            await adapter._poll_loop()
            assert [e["platform_state"] for e in events] == ["retrying", "retrying"]
            assert adapter.send_path_degraded is True
            assert len(sleeps) == 6
        finally:
            hold_body.set()
            await session.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())



def _send_audio(monkeypatch, tmp_path, responses, *, document=False, extension=".mp3"):
    from unittest.mock import AsyncMock, Mock

    wx = load_mirror_plugin("weixin", "adapter")
    adapter = _adapter(wx)
    adapter._send_session = _FakeSession()
    adapter._cdn_base_url = "https://cdn.example"
    adapter._token_store = Mock()
    adapter._token_store.get.return_value = "context"
    monkeypatch.setattr(type(adapter), "name", property(lambda self: "Weixin"), raising=False)
    upload = AsyncMock(side_effect=responses)
    body = AsyncMock(return_value="media")
    send = AsyncMock(return_value={"ret": 0})
    monkeypatch.setattr(wx, "_get_upload_url", upload)
    monkeypatch.setattr(wx, "_upload_ciphertext", body)
    monkeypatch.setattr(wx, "_send_items", send)
    audio = tmp_path / ("audio" + extension)
    audio.write_bytes(b"test audio")
    method = adapter.send_document if document else adapter.send_voice
    result = asyncio.run(method("chat", str(audio), caption="single caption"))
    return wx, result, [call.kwargs for call in upload.await_args_list], body.await_count, [
        call.kwargs["item_list"][0] for call in send.await_args_list]


def test_voice_retries_only_upload_negotiation_on_file_rate_limit(monkeypatch, tmp_path):
    for extension in (".mp3", ".silk"):
        wx, result, requests, uploads, items = _send_audio(
            monkeypatch, tmp_path, [{"ret": -2}, {"upload_param": "ok"}], extension=extension)
        assert result.success, result.error
        assert [req["media_type"] for req in requests] == [wx.MEDIA_FILE, wx.MEDIA_VOICE]
        assert all(req["context_token"] == "context" for req in requests)
        assert uploads == 1
        assert [item["type"] for item in items] == [wx.ITEM_TEXT, wx.ITEM_VOICE]
        assert (items[1]["voice_item"]["encode_type"] == 6) == (extension == ".silk")


def test_voice_preserves_file_success_and_bounds_retries(monkeypatch, tmp_path):
    wx, result, requests, uploads, items = _send_audio(monkeypatch, tmp_path, [{"upload_param": "ok"}])
    assert result.success and uploads == 1 and len(requests) == 1
    assert items[-1]["type"] == wx.ITEM_FILE
    for replies, document in (([{"ret": -2}], True), ([{"ret": -14}], False),
                              ([{"ret": -2, "errmsg": "prepare failed"}], False),
                              ([{"ret": -2}, {"ret": -2}], False)):
        _, result, requests, uploads, items = _send_audio(monkeypatch, tmp_path, replies, document=document)
        assert not result.success
        assert len(requests) == len(replies)
        assert uploads == 0 and not items
