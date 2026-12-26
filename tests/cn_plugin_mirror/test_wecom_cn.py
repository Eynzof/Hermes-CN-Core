"""[CN-fork] P-184: WeCom mirror patch (dashboard metadata + connection state machine)."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from tests.cn_plugin_mirror.conftest import load_mirror_plugin
from tests.waiting import async_wait_until


@pytest.fixture
def wecom(monkeypatch, tmp_path):
    """Load the mirrored WeCom adapter module with isolated env and registered platform."""
    import os

    from gateway.platform_registry import PlatformEntry, platform_registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in [n for n in os.environ if n.startswith("WECOM_")]:
        monkeypatch.delenv(name)
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    module = load_mirror_plugin("wecom", "adapter")
    reg = load_mirror_plugin("wecom", "register")
    kwargs = reg.platform_kwargs()
    platform_registry._entries.pop("wecom", None)
    platform_registry.register(PlatformEntry(source="plugin", **kwargs))
    return module


def _adapter(wecom, ws_url: str, **extra):
    adapter = wecom.WeComAdapter(
        PlatformConfig(
            enabled=True,
            extra={"bot_id": "bot-test", "secret": "secret-test", "websocket_url": ws_url, **extra},
        )
    )
    adapter._write_runtime_status_safe = lambda _context, **kw: adapter.__dict__.setdefault("states", []).append(kw)
    return adapter


def test_dashboard_metadata_and_exported_env_schema(wecom):
    import hermes_yaml as yaml
    from gateway.platform_registry import PlatformEntry
    from hermes_cli.config import _manifest_env_info
    from hermes_cli.web_routers.messaging import _messaging_platform_payload
    from hermes_cli.web_server_messaging import _build_catalog_entry
    from tests.cn_plugin_mirror.conftest import mirror_plugin_dir

    reg = load_mirror_plugin("wecom", "register")
    kwargs = reg.platform_kwargs()

    assert kwargs["dashboard_label"] == "WeCom (AI Bot)"
    assert "websocket" in kwargs["dashboard_description"].lower()
    assert "send-only" not in kwargs["dashboard_description"].lower()
    assert "91770" not in kwargs["docs_url"]
    assert "developer.work.weixin.qq.com/document/path/" in kwargs["docs_url"]
    assert kwargs["dashboard_required_env"] == ("WECOM_BOT_ID", "WECOM_SECRET")
    for key in ("WECOM_BOT_ID", "WECOM_SECRET", "WECOM_DM_POLICY", "WECOM_GROUP_POLICY", "WECOM_ALLOWED_USERS"):
        assert key in kwargs["dashboard_env_vars"]

    manifest = yaml.safe_load((mirror_plugin_dir("wecom") / "plugin.yaml").read_text(encoding="utf-8"))
    env_table = _manifest_env_info([("wecom", manifest)])
    entry = PlatformEntry(source="plugin", **kwargs)
    card = _build_catalog_entry("wecom", entry, env_table)
    payload = _messaging_platform_payload(card, {}, None)
    by_key = {item["key"]: item for item in payload["env_vars"]}

    assert by_key["WECOM_BOT_ID"]["required"] is True
    assert by_key["WECOM_SECRET"]["required"] is True
    assert {"WECOM_DM_POLICY", "WECOM_GROUP_POLICY", "WECOM_ALLOWED_USERS"} <= set(by_key)


def test_subscribe_auth_error_marks_non_retryable_fatal(wecom):
    websockets = pytest.importorskip("websockets")

    async def run():
        async def serve(ws):
            frame = json.loads(await ws.recv())
            assert frame["cmd"] == "aibot_subscribe"
            await ws.send(json.dumps({
                "headers": {"req_id": frame["headers"]["req_id"]},
                "errcode": 40001,
                "errmsg": "invalid secret",
            }))

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(wecom, url)
            ok = await adapter.connect()
            await adapter.disconnect()
            return ok, adapter

    ok, adapter = asyncio.run(run())
    assert ok is False
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "wecom_auth_failed"
    assert adapter.fatal_error_retryable is False
    assert adapter.states[-1]["platform_state"] == "fatal"
    assert adapter.states[-1]["error_code"] == "wecom_auth_failed"
    assert all(s["platform_state"] != "connected" for s in adapter.states)


def test_listen_loop_reports_retrying_while_disconnected_and_connected_on_recovery(wecom, monkeypatch):
    websockets = pytest.importorskip("websockets")
    monkeypatch.setattr(wecom, "RECONNECT_BACKOFF", [0.01])

    async def run():
        attempt = 0
        allow_second_ack = asyncio.Event()
        second_seen = asyncio.Event()
        hold_second = asyncio.Event()

        async def serve(ws):
            nonlocal attempt
            attempt += 1
            frame = json.loads(await ws.recv())
            req_id = frame["headers"]["req_id"]
            if attempt == 1:
                await ws.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                await ws.close(code=1012, reason="restart")
            else:
                second_seen.set()
                await allow_second_ack.wait()
                await ws.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                await hold_second.wait()

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(wecom, url)
            try:
                assert await adapter.connect() is True
                assert adapter.states[-1]["platform_state"] == "connected"

                await asyncio.wait_for(second_seen.wait(), timeout=5.0)
                await async_wait_until(
                    lambda: any(
                        s["platform_state"] == "retrying" and s["error_code"] == "wecom_ws_disconnected"
                        for s in adapter.states
                    )
                )
                assert adapter.send_path_degraded is True

                allow_second_ack.set()
                await async_wait_until(
                    lambda: len(adapter.states) >= 3 and adapter.states[-1]["platform_state"] == "connected"
                )
                assert adapter.states[-1]["error_code"] is None
                assert adapter.send_path_degraded is False
            finally:
                allow_second_ack.set()
                hold_second.set()
                await adapter.disconnect()
            return adapter.states

    states = asyncio.run(run())
    observed = [(s["platform_state"], s["error_code"]) for s in states]
    assert ("connected", None) in observed
    assert ("retrying", "wecom_ws_disconnected") in observed
    assert observed[-1] == ("disconnected", None)


def test_reconnect_subscribe_auth_error_notifies_fatal_and_stops(wecom, monkeypatch):
    websockets = pytest.importorskip("websockets")
    monkeypatch.setattr(wecom, "RECONNECT_BACKOFF", [0.01])

    async def run():
        attempt = 0

        async def serve(ws):
            nonlocal attempt
            attempt += 1
            frame = json.loads(await ws.recv())
            req_id = frame["headers"]["req_id"]
            if attempt == 1:
                await ws.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                await ws.close(code=1012, reason="bounce")
            else:
                await ws.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 40001, "errmsg": "secret revoked"}))

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(wecom, url)
            fatal_handler = AsyncMock()
            adapter.set_fatal_error_handler(fatal_handler)
            try:
                assert await adapter.connect() is True
                await async_wait_until(lambda: adapter._listen_task.done())
            finally:
                await adapter.disconnect()
            return adapter, fatal_handler, attempt

    adapter, fatal_handler, attempts = asyncio.run(run())
    assert attempts == 2
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "wecom_auth_failed"
    assert adapter.fatal_error_retryable is False
    assert adapter.states[-1]["platform_state"] == "fatal"
    assert adapter.states[-1]["error_code"] == "wecom_auth_failed"
    fatal_handler.assert_awaited_once_with(adapter)


def test_disconnected_event_reports_fatal_wecom_kicked_and_does_not_reconnect(wecom, monkeypatch):
    websockets = pytest.importorskip("websockets")
    monkeypatch.setattr(wecom, "RECONNECT_BACKOFF", [0.01])

    async def run():
        connections = 0
        hold = asyncio.Event()

        async def serve(ws):
            nonlocal connections
            connections += 1
            frame = json.loads(await ws.recv())
            req_id = frame["headers"]["req_id"]
            await ws.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
            await ws.send(json.dumps({
                "cmd": "aibot_event_callback",
                "headers": {"req_id": "evt-kick-1"},
                "body": {"event_type": "disconnected_event"},
            }))
            await hold.wait()

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            adapter = _adapter(wecom, url)
            fatal_handler = AsyncMock()
            adapter.set_fatal_error_handler(fatal_handler)
            try:
                assert await adapter.connect() is True
                await async_wait_until(lambda: adapter._listen_task.done())
                ws_after_kick = adapter._ws
                running_after_kick = adapter._running
            finally:
                hold.set()
                await adapter.disconnect()
            return adapter, fatal_handler, connections, ws_after_kick, running_after_kick

    adapter, fatal_handler, connections, ws_after_kick, running_after_kick = asyncio.run(run())
    assert connections == 1
    assert ws_after_kick is None
    assert running_after_kick is False
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "wecom_kicked"
    assert adapter.fatal_error_retryable is False
    assert adapter.states[-1]["platform_state"] == "fatal"
    assert adapter.states[-1]["error_code"] == "wecom_kicked"
    fatal_handler.assert_awaited_once_with(adapter)
