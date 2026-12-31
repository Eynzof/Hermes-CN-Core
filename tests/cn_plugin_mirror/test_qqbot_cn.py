"""[CN-fork] P-038 / P-185: QQ Bot mirror patches (hidden ffmpeg console, env policy, markdown fallback, state & TLS)."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from tests.cn_plugin_mirror.conftest import load_mirror_plugin, mirror_plugin_dir
from tests.waiting import async_wait_until


# --- P-038: Windows hidden ffmpeg console ------------------------------------------------------------------------


def test_hidden_console_kwargs_follow_platform(monkeypatch):
    qq = load_mirror_plugin("qqbot", "adapter")
    import hermes_cli._subprocess_compat as compat

    monkeypatch.setattr(compat, "IS_WINDOWS", False)
    assert qq._hidden_console_kwargs() == {}
    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat, "windows_hide_flags", lambda: 0x08000000)
    assert qq._hidden_console_kwargs() == {"creationflags": 0x08000000}


def test_ffmpeg_conversion_passes_hidden_console_flags(monkeypatch, tmp_path):
    qq = load_mirror_plugin("qqbot", "adapter")
    monkeypatch.setattr(qq, "_hidden_console_kwargs", lambda: {"creationflags": 123})
    captured = {}

    class _Proc:
        returncode = 1
        stderr = None

        async def wait(self):
            return 1

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(qq.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(qq.QQAdapter, "_log_tag", property(lambda self: "QQBot"))
    adapter = object.__new__(qq.QQAdapter)
    result = asyncio.run(adapter._convert_ffmpeg_to_wav(str(tmp_path / "in.amr"), str(tmp_path / "out.wav")))
    assert result is None
    assert captured["creationflags"] == 123


# --- P-185: env policy, markdown fallback, handshake/state machine, TLS ------------------------------------------


@pytest.fixture
def qq(monkeypatch, tmp_path):
    """Load the mirrored QQBot adapter module with isolated env and registered platform."""
    import os

    from gateway.platform_registry import PlatformEntry, platform_registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in [n for n in os.environ if n.startswith(("QQ_", "QQBOT_"))]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS", raising=False)
    for name in ("http_proxy", "https_proxy", "all_proxy", "wss_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "WSS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    module = load_mirror_plugin("qqbot", "adapter")
    reg = load_mirror_plugin("qqbot", "register")
    platform_registry._entries.pop("qqbot", None)
    platform_registry.register(PlatformEntry(source="plugin", **reg.platform_kwargs()))
    return module


def _adapter(qq, **extra):
    adapter = qq.QQAdapter(
        PlatformConfig(enabled=True, extra={"app_id": "1020001", "client_secret": "sec-test", **extra})
    )
    adapter._write_runtime_status_safe = lambda _context, **kw: adapter.__dict__.setdefault("states", []).append(kw)
    adapter._acquire_platform_lock = lambda *_a, **_k: True
    adapter._release_platform_lock = lambda *_a, **_k: None
    return adapter


def test_env_policy_and_markdown_override_config_and_export_schema(qq, monkeypatch):
    import hermes_yaml as yaml
    from gateway.platform_registry import PlatformEntry
    from gateway.run import _own_policy_open_startup_violation
    from hermes_cli.config import _manifest_env_info
    from hermes_cli.web_routers.messaging import _messaging_platform_payload
    from hermes_cli.web_server_messaging import _build_catalog_entry

    gw_env = load_mirror_plugin("qqbot", "gateway_env")
    reg = load_mirror_plugin("qqbot", "register")

    # Defaults when nothing is configured
    default_adapter = _adapter(qq)
    assert default_adapter._dm_policy == "pairing"
    assert default_adapter._group_policy == "pairing"
    assert default_adapter._markdown_support is True

    # Env takes precedence over config.yaml extra defaults
    monkeypatch.setenv("QQ_APP_ID", "1020001")
    monkeypatch.setenv("QQ_CLIENT_SECRET", "sec-test")
    monkeypatch.setenv("QQ_DM_POLICY", "allowlist")
    monkeypatch.setenv("QQ_GROUP_POLICY", "open")
    monkeypatch.setenv("QQ_MARKDOWN_SUPPORT", "false")
    monkeypatch.setenv("QQ_ALLOWED_USERS", "user-1")
    monkeypatch.setenv("QQ_GROUP_ALLOWED_USERS", "grp-1")

    seed = gw_env.env_enablement()
    assert seed["dm_policy"] == "allowlist"
    assert seed["group_policy"] == "open"
    assert seed["markdown_support"] is False
    assert gw_env.AUTHZ["own_policy_env"] == ("QQ_DM_POLICY", "QQ_GROUP_POLICY")

    overridden = _adapter(qq, dm_policy="pairing", group_policy="disabled", markdown_support=True)
    assert overridden._dm_policy == "allowlist"
    assert overridden._group_policy == "open"
    assert overridden._markdown_support is False
    assert overridden._is_dm_allowed("user-1") is True
    assert overridden._is_dm_allowed("stranger") is False
    assert overridden._is_group_allowed("any-group", "member") is True

    # Verify all 4 QQ_GROUP_POLICY values
    monkeypatch.setenv("QQ_GROUP_POLICY", "allowlist")
    allow_grp = _adapter(qq)
    assert allow_grp._is_group_allowed("grp-1", "member") is True
    assert allow_grp._is_group_allowed("grp-other", "member") is False

    for closed_policy in ("pairing", "disabled"):
        monkeypatch.setenv("QQ_GROUP_POLICY", closed_policy)
        closed_grp = _adapter(qq)
        assert closed_grp._is_group_allowed("grp-1", "member") is False

    # Group intake alone needs no allow-all consent. Open DMs still require it.
    monkeypatch.setenv("QQ_GROUP_POLICY", "open")
    cfg = GatewayConfig(platforms={Platform("qqbot"): PlatformConfig(enabled=True, extra={})})
    assert _own_policy_open_startup_violation(cfg) is None
    monkeypatch.setenv("QQ_DM_POLICY", "open")
    monkeypatch.setenv("QQ_GROUP_POLICY", "pairing")
    assert _own_policy_open_startup_violation(cfg) is not None
    monkeypatch.setenv("QQ_ALLOW_ALL_USERS", "true")
    assert _own_policy_open_startup_violation(cfg) is None

    # Exported dashboard env schema includes QQ_DM_POLICY, QQ_GROUP_POLICY, QQ_MARKDOWN_SUPPORT
    manifest = yaml.safe_load((mirror_plugin_dir("qqbot") / "plugin.yaml").read_text(encoding="utf-8"))
    env_table = _manifest_env_info([("qqbot", manifest)])
    entry = PlatformEntry(source="plugin", **reg.platform_kwargs())
    card = _build_catalog_entry("qqbot", entry, env_table)
    payload = _messaging_platform_payload(card, {}, None)
    by_key = {item["key"]: item for item in payload["env_vars"]}
    assert {"QQ_APP_ID", "QQ_CLIENT_SECRET", "QQ_DM_POLICY", "QQ_GROUP_POLICY", "QQ_MARKDOWN_SUPPORT"} <= set(by_key)
    assert by_key["QQ_DM_POLICY"]["description"]
    assert by_key["QQ_GROUP_POLICY"]["description"]


@pytest.mark.parametrize("status_code,api_body", [
    (400, {"code": 40054001, "message": "not allowed to use markdown"}),
    (403, {"code": 11253, "message": "markdown permission denied"}),
])
@pytest.mark.parametrize("chat_type", ["c2c", "group"])
def test_markdown_permission_error_degrades_to_plain_text_and_warns(qq, caplog, status_code, api_body, chat_type):
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        if body.get("msg_type") == 2:
            return httpx.Response(status_code, json=api_body)
        return httpx.Response(200, json={"id": f"msg-{len(sent_payloads)}"})

    async def run():
        adapter = _adapter(qq, markdown_support=True)
        adapter._running = True
        adapter._ws_ready = True
        adapter._ws = SimpleNamespace(closed=False)
        adapter._access_token = "tok-1"
        adapter._token_expires_at = 10**12
        adapter._chat_type_map["target-1"] = chat_type
        adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            first = await adapter.send("target-1", "**Hello** `world`", reply_to="in-1")
            second = await adapter.send("target-1", "**Again**", reply_to="in-2")
            return adapter, first, second
        finally:
            await adapter._http_client.aclose()

    with caplog.at_level(logging.WARNING, logger=qq.logger.name):
        adapter, first, second = asyncio.run(run())

    assert first.success is True
    assert second.success is True
    assert adapter._markdown_support is False
    # First send: msg_type=2 rejected -> immediate retry msg_type=0; second send: msg_type=0 directly
    assert [p["msg_type"] for p in sent_payloads] == [2, 0, 0]
    assert sent_payloads[1]["content"] == "Hello world"
    assert sent_payloads[1]["msg_seq"] != sent_payloads[0]["msg_seq"]
    assert sent_payloads[2]["content"] == "Again"
    assert any(r.levelno == logging.WARNING and "markdown" in r.getMessage().lower() for r in caplog.records)


def test_non_markdown_400_does_not_disable_markdown(qq):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": 40034001, "message": "invalid openid"})

    async def run():
        adapter = _adapter(qq, markdown_support=True)
        adapter._running = True
        adapter._ws_ready = True
        adapter._ws = SimpleNamespace(closed=False)
        adapter._access_token = "tok-1"
        adapter._token_expires_at = 10**12
        adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await adapter.send("target-1", "**Hello**")
            return adapter, result
        finally:
            await adapter._http_client.aclose()

    adapter, result = asyncio.run(run())
    assert result.success is False
    assert adapter._markdown_support is True


def test_connect_waits_for_hello_identify_ready_before_marking_connected(qq):
    websockets = pytest.importorskip("websockets")

    async def run():
        identify_received = asyncio.Event()
        release_ready = asyncio.Event()
        hold = asyncio.Event()
        seen_ops: list[int] = []

        async def serve(ws):
            await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}))
            ident = json.loads(await ws.recv())
            seen_ops.append(ident["op"])
            identify_received.set()
            await release_ready.wait()
            await ws.send(json.dumps({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-ready-1"}}))
            await hold.wait()

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(qq)
            adapter._ensure_token = AsyncMock(return_value="tok-1")
            adapter._get_gateway_url = AsyncMock(return_value=ws_url)

            connect_task = asyncio.create_task(adapter.connect())
            try:
                await asyncio.wait_for(identify_received.wait(), timeout=5.0)
                assert not connect_task.done()
                assert not any(s.get("platform_state") == "connected" for s in adapter.__dict__.get("states", []))

                release_ready.set()
                assert await asyncio.wait_for(connect_task, timeout=5.0) is True
                assert seen_ops == [2]
                assert adapter._session_id == "sess-ready-1"
                assert adapter.states[-1]["platform_state"] == "connected"
            finally:
                release_ready.set()
                hold.set()
                if not connect_task.done():
                    connect_task.cancel()
                    try:
                        await connect_task
                    except asyncio.CancelledError:
                        pass
                await adapter.disconnect()

    asyncio.run(run())


def test_connect_fails_when_ready_handshake_times_out(qq):
    websockets = pytest.importorskip("websockets")

    async def run():
        hold = asyncio.Event()

        async def serve(ws):
            await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}))
            await ws.recv()  # Identify received, intentionally withhold READY
            await hold.wait()

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(qq)
            adapter._handshake_timeout = 0.2
            adapter._ensure_token = AsyncMock(return_value="tok-1")
            adapter._get_gateway_url = AsyncMock(return_value=ws_url)
            try:
                ok = await adapter.connect()
            finally:
                hold.set()
                await adapter.disconnect()
            return ok, adapter

    ok, adapter = asyncio.run(run())
    assert ok is False
    assert adapter.fatal_error_code == "qq_connect_error"
    assert adapter.fatal_error_retryable is True
    assert all(s["platform_state"] != "connected" for s in adapter.states)


@pytest.mark.parametrize("close_code,expected_error_code", [
    (4004, "qq_auth_failed"),
    (4014, "qq_intent_not_authorized"),
    (4914, "qq_bot_offline_or_sandbox"),
    (4915, "qq_bot_banned"),
])
def test_handshake_fatal_close_codes_never_mark_connected(qq, close_code, expected_error_code):
    websockets = pytest.importorskip("websockets")

    async def run():
        async def serve(ws):
            await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}))
            await ws.recv()  # Identify
            await ws.close(code=close_code, reason="rejected")

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(qq)
            adapter._ensure_token = AsyncMock(return_value="tok-1")
            adapter._get_gateway_url = AsyncMock(return_value=ws_url)
            ok = await adapter.connect()
            await adapter.disconnect()
            return ok, adapter

    ok, adapter = asyncio.run(run())
    assert ok is False
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == expected_error_code
    assert adapter.fatal_error_retryable is False
    assert adapter.states[-1]["platform_state"] == "fatal"
    assert adapter.states[-1]["error_code"] == expected_error_code
    assert all(s["platform_state"] != "connected" for s in adapter.states)


def test_token_auth_failure_reports_fatal_qq_auth_failed(qq, monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 11244, "message": "invalid appSecret"})

    monkeypatch.setattr(qq, "platform_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def run():
        adapter = _adapter(qq)
        ok = await adapter.connect()
        await adapter.disconnect()
        return ok, adapter

    ok, adapter = asyncio.run(run())
    assert ok is False
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "qq_auth_failed"
    assert adapter.fatal_error_retryable is False
    assert adapter.states[-1]["platform_state"] == "fatal"
    assert adapter.states[-1]["error_code"] == "qq_auth_failed"


def test_reconnect_reports_retrying_and_recovers_after_handshake(qq, monkeypatch):
    websockets = pytest.importorskip("websockets")
    monkeypatch.setattr(qq, "RECONNECT_BACKOFF", [0.01])

    async def run():
        attempt = 0
        second_seen = asyncio.Event()
        release_second = asyncio.Event()
        hold_second = asyncio.Event()

        async def serve(ws):
            nonlocal attempt
            attempt += 1
            await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}))
            auth = json.loads(await ws.recv())
            if attempt == 1:
                assert auth["op"] == 2
                await ws.send(json.dumps({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-1"}}))
                await ws.close(code=4009, reason="timeout")
            else:
                second_seen.set()
                await release_second.wait()
                if auth["op"] == 6:
                    await ws.send(json.dumps({"op": 0, "t": "RESUMED", "s": 2, "d": {}}))
                else:
                    await ws.send(json.dumps({"op": 0, "t": "READY", "s": 2, "d": {"session_id": "sess-2"}}))
                await hold_second.wait()

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(qq)
            adapter._ensure_token = AsyncMock(return_value="tok-1")
            adapter._get_gateway_url = AsyncMock(return_value=ws_url)
            try:
                assert await adapter.connect() is True
                assert adapter.states[-1]["platform_state"] == "connected"

                await asyncio.wait_for(second_seen.wait(), timeout=5.0)
                await async_wait_until(
                    lambda: any(
                        s["platform_state"] == "retrying" and s["error_code"] == "qq_ws_disconnected"
                        for s in adapter.states
                    )
                )
                assert adapter.send_path_degraded is True

                release_second.set()
                await async_wait_until(
                    lambda: len(adapter.states) >= 3 and adapter.states[-1]["platform_state"] == "connected"
                )
                assert adapter.states[-1]["error_code"] is None
                assert adapter.send_path_degraded is False
            finally:
                release_second.set()
                hold_second.set()
                await adapter.disconnect()
            return adapter.states

    states = asyncio.run(run())
    observed = [(s["platform_state"], s["error_code"]) for s in states]
    assert ("retrying", "qq_ws_disconnected") in observed
    assert ("connected", None) in observed


@pytest.mark.parametrize("close_code,expected_error_code", [
    (4004, "qq_auth_failed"),
    (4014, "qq_intent_not_authorized"),
    (4914, "qq_bot_offline_or_sandbox"),
    (4915, "qq_bot_banned"),
])
def test_live_fatal_close_notifies_gateway_without_reconnecting(qq, monkeypatch, close_code, expected_error_code):
    websockets = pytest.importorskip("websockets")
    monkeypatch.setattr(qq, "RECONNECT_BACKOFF", [0.01])

    async def run():
        connections = 0

        async def serve(ws):
            nonlocal connections
            connections += 1
            await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}))
            await ws.recv()
            await ws.send(json.dumps({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-live"}}))
            await ws.close(code=close_code, reason="fatal")

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(qq)
            fatal_handler = AsyncMock()
            adapter.set_fatal_error_handler(fatal_handler)
            adapter._ensure_token = AsyncMock(return_value="tok-1")
            adapter._get_gateway_url = AsyncMock(return_value=ws_url)
            try:
                assert await adapter.connect() is True
                await async_wait_until(lambda: adapter._listen_task.done())
            finally:
                await adapter.disconnect()
            return adapter, fatal_handler, connections

    adapter, fatal_handler, connections = asyncio.run(run())
    assert connections == 1
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == expected_error_code
    assert adapter.fatal_error_retryable is False
    assert adapter.states[-1]["platform_state"] == "fatal"
    assert adapter.states[-1]["error_code"] == expected_error_code
    fatal_handler.assert_awaited_once_with(adapter)


def test_open_ws_passes_certifi_ssl_context_to_aiohttp(qq, monkeypatch):
    import ssl

    import agent.ssl_verify as ssl_verify

    sentinel_ctx = object()
    captured: dict = {}

    monkeypatch.setattr(ssl_verify, "certifi_bundle_path", lambda: "/fake/cacert.pem")

    def fake_create_default_context(*, cafile=None):
        captured["cafile"] = cafile
        return sentinel_ctx

    class FakeConnector:
        def __init__(self, *, ssl=None):
            captured["connector_ssl"] = ssl

    class FakeSession:
        closed = False

        def __init__(self, *, trust_env=None, connector=None):
            captured["trust_env"] = trust_env
            captured["connector"] = connector

        async def ws_connect(self, url, **kwargs):
            captured["url"] = url
            return SimpleNamespace(closed=False)

        async def close(self):
            self.closed = True

    monkeypatch.setattr(ssl, "create_default_context", fake_create_default_context)
    monkeypatch.setattr(qq.aiohttp, "TCPConnector", FakeConnector)
    monkeypatch.setattr(qq.aiohttp, "ClientSession", FakeSession)

    adapter = _adapter(qq)
    asyncio.run(adapter._open_ws("wss://api.sgroup.qq.com/websocket"))

    assert captured["cafile"] == "/fake/cacert.pem"
    assert captured["connector_ssl"] is sentinel_ctx
    assert isinstance(captured["connector"], FakeConnector)
