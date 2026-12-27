"""[CN-fork] P-139 / P-140: DingTalk mirror patches (media + proactive push, access, connection state, errors)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionSource
from tests.cn_plugin_mirror.conftest import load_mirror_plugin
from tests.waiting import async_wait_until

OWNER_STAFF, OWNER_SENDER = "staffOwner", "$:LWCP_v1:$owner"
GUEST_STAFF, GUEST_SENDER = "staffGuest", "$:LWCP_v1:$guest"
WEBHOOK = "https://oapi.dingtalk.com/robot/sendBySession?session=SECRET"


@pytest.fixture
def dt(monkeypatch, tmp_path):
    """The adapter module, with ``dingtalk`` registered as the gateway would and no inherited settings."""
    import os

    from gateway.platform_registry import PlatformEntry, platform_registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in [n for n in os.environ if n.startswith("DINGTALK_")]:
        monkeypatch.delenv(name)
    module = load_mirror_plugin("dingtalk", "adapter")
    if not platform_registry.is_registered("dingtalk"):
        platform_registry.register(PlatformEntry(
            source="plugin", **load_mirror_plugin("dingtalk", "register").platform_kwargs()))
    return module


def _adapter(dt, **extra):
    adapter = dt.DingTalkAdapter(PlatformConfig(enabled=True, extra={"client_id": "id", "client_secret": "s", **extra}))
    adapter._write_runtime_status_safe = lambda _context, **kw: adapter.__dict__.setdefault("states", []).append(kw)
    return adapter


def _message(text="hi", /, *, staff=OWNER_STAFF, sender=OWNER_SENDER, group=False, **fields):
    return SimpleNamespace(**{
        "message_id": f"m-{text}-{staff}", "conversation_id": "cidG" if group else "cidD", "conversation_type": "2" if group else "1",
        "sender_id": sender, "sender_staff_id": staff, "sender_nick": "nick", "message_type": "text", "text": {"content": text},
        "is_in_at_list": True, "session_webhook": WEBHOOK, "session_webhook_expired_time": 0, "create_at": None, **fields})


def _runner(adapter):
    from gateway.run import GatewayRunner

    platform = Platform("dingtalk")
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={platform: adapter.config})
    runner.adapters = {platform: adapter}
    runner.pairing_store = MagicMock()
    runner.pairing_store.is_approved.return_value = False
    return runner


def _source(sender, chat_type="dm"):
    return SessionSource(platform=Platform("dingtalk"), user_id=sender, chat_id="cid", user_name="n", chat_type=chat_type)


async def _receive(adapter, *messages):
    """Run inbound messages through the adapter; return the events it hands to the gateway."""
    events = []

    async def handle(event):
        events.append(event)

    adapter.handle_message = handle
    adapter._resolve_media_codes = AsyncMock()
    adapter._cache_media_locally = AsyncMock(side_effect=lambda urls, types, _m: (urls, types))
    for message in messages:
        await adapter._on_message(message)
    await asyncio.gather(*adapter._bg_tasks)
    return events


# --- who may talk to the bot -------------------------------------------------------------------------------------


def test_staff_id_on_the_allowlist_authorizes_its_sender_in_the_gateway(dt, monkeypatch):
    monkeypatch.setenv("DINGTALK_ALLOWED_USERS", OWNER_STAFF)
    adapter = _adapter(dt)
    runner = _runner(adapter)
    assert runner._is_user_authorized(_source(OWNER_SENDER)) is False  # staffId not seen yet
    asyncio.run(_receive(adapter, _message(), _message(staff=GUEST_STAFF, sender=GUEST_SENDER)))
    assert runner._is_user_authorized(_source(OWNER_SENDER)) is True
    assert runner._is_user_authorized(_source(OWNER_SENDER, "group")) is True
    assert runner._is_user_authorized(_source(GUEST_SENDER)) is False
    monkeypatch.setenv("DINGTALK_ALLOWED_USERS", GUEST_STAFF)  # removing the entry takes effect at once
    assert runner._is_user_authorized(_source(OWNER_SENDER)) is False


def test_allowlist_alone_drops_strangers_and_pairing_policy_lets_them_ask(dt, monkeypatch):
    monkeypatch.setenv("DINGTALK_ALLOWED_USERS", OWNER_STAFF)
    guest = _message(staff=GUEST_STAFF, sender=GUEST_SENDER)
    strict = _adapter(dt)
    assert asyncio.run(_receive(strict, guest)) == []
    assert _runner(strict)._get_unauthorized_dm_behavior(Platform("dingtalk")) == "ignore"
    monkeypatch.setenv("DINGTALK_DM_POLICY", "pairing")
    pairing = _adapter(dt)
    assert len(asyncio.run(_receive(pairing, guest))) == 1
    runner = _runner(pairing)
    assert runner._get_unauthorized_dm_behavior(Platform("dingtalk")) == "pair"
    assert runner._is_user_authorized(_source(GUEST_SENDER)) is False  # asking is not access


def test_allowlist_is_read_per_message(dt, monkeypatch):
    monkeypatch.setenv("DINGTALK_ALLOWED_USERS", OWNER_STAFF)
    adapter = _adapter(dt)
    assert adapter._is_user_allowed(GUEST_SENDER, GUEST_STAFF) is False
    monkeypatch.setenv("DINGTALK_ALLOWED_USERS", f"{OWNER_STAFF},{GUEST_SENDER}")  # what approving a code writes
    assert adapter._is_user_allowed(GUEST_SENDER, GUEST_STAFF) is True


def test_strangers_get_no_thinking_reaction_and_no_download(dt, monkeypatch):
    monkeypatch.setenv("DINGTALK_DM_POLICY", "pairing")

    async def run(authorized):
        adapter = _adapter(dt)
        adapter.set_authorization_check(lambda *_a, **_k: authorized)
        adapter._send_emotion = AsyncMock()
        picture = _message("", message_type="picture", text=None, image_content=SimpleNamespace(download_code="code"))
        [event] = await _receive(adapter, picture)
        return adapter, event

    adapter, event = asyncio.run(run(False))
    adapter._send_emotion.assert_not_awaited()
    adapter._resolve_media_codes.assert_not_awaited()
    assert event.media_urls == [] and event.text  # still reaches the gateway, which may offer a pairing code
    adapter, event = asyncio.run(run(True))
    adapter._send_emotion.assert_awaited_once()
    assert event.media_urls == ["code"]


def test_reactions_can_be_turned_off(dt, monkeypatch):
    assert _adapter(dt)._reactions_enabled() is True
    assert _adapter(dt, reactions=False)._reactions_enabled() is False
    monkeypatch.setenv("DINGTALK_REACTIONS", "false")
    assert _adapter(dt)._reactions_enabled() is False


@pytest.mark.parametrize("current, saved", [
    ("", {"DINGTALK_ALLOWED_USERS": OWNER_STAFF, "DINGTALK_DM_POLICY": "pairing"}),
    ("other", {"DINGTALK_ALLOWED_USERS": f"other,{OWNER_STAFF}"}),
    (OWNER_STAFF, {}),
])
def test_qr_setup_admits_whoever_scanned(dt, monkeypatch, current, saved):
    monkeypatch.setenv("DINGTALK_ALLOWED_USERS", current)
    written = {}
    dt._allow_scanner(OWNER_STAFF, written.__setitem__)
    assert written == saved


# --- connection state --------------------------------------------------------------------------------------------


class _FakeClient:
    OPEN_CONNECTION_API = "https://api.dingtalk.com/v1.0/gateway/connections/open"

    def __init__(self, credential):
        self.credential, self.callback_handler_map, self.websocket, self.frames = credential, {}, None, []

    def register_callback_handler(self, topic, handler):
        self.callback_handler_map[topic] = handler

    def pre_start(self):
        pass

    async def background_task(self, frame):
        self.frames.append(frame)


@pytest.fixture
def stream(dt, monkeypatch):
    """The Stream module, with a stand-in SDK client and fast retries."""
    module = load_mirror_plugin("dingtalk", "stream")
    monkeypatch.setattr(dt, "DINGTALK_STREAM_AVAILABLE", True)
    monkeypatch.setattr(dt, "CARD_SDK_AVAILABLE", False)
    monkeypatch.setattr(dt, "RECONNECT_BACKOFF", [0.01])
    monkeypatch.setattr(dt, "_STABLE_CONNECTION_S", 0.0)
    monkeypatch.setattr(dt, "dingtalk_stream", SimpleNamespace(
        DingTalkStreamClient=_FakeClient, Credential=lambda i, s: SimpleNamespace(client_id=i, client_secret=s),
        ChatbotMessage=SimpleNamespace(TOPIC="/v1.0/im/bot/messages/get")))
    monkeypatch.setattr(dt._IncomingHandler, "__init__", lambda self, *_a: None)
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    return module


def _response(status, body):
    return SimpleNamespace(status_code=status, json=lambda: body)


def test_connect_returns_only_once_the_socket_is_open_and_reopens_a_recycled_one(dt, stream, monkeypatch):
    websockets = pytest.importorskip("websockets")

    async def run():
        sockets, hold = [], asyncio.Event()

        async def serve(ws):
            sockets.append(ws)
            await ws.send(json.dumps({"n": len(sockets)}))
            await hold.wait()

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            endpoint = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws"
            monkeypatch.setattr("requests.post", lambda *_a, **_k: _response(200, {"endpoint": endpoint, "ticket": "t"}))
            adapter = _adapter(dt)
            assert await adapter.connect() is True
            assert len(sockets) == 1 and adapter.send_path_degraded is False
            assert adapter.states[-1]["platform_state"] == "connected"
            client = adapter._stream_client
            await async_wait_until(lambda: client.frames == [{"n": 1}])
            await sockets[0].close()  # DingTalk recycles connections routinely
            await async_wait_until(lambda: client.frames == [{"n": 1}, {"n": 2}])
            assert all(state["platform_state"] == "connected" for state in adapter.states)
            hold.set()
            await adapter.disconnect()

    asyncio.run(run())


def test_wrong_credentials_fail_connect_with_a_reason(dt, stream, monkeypatch):
    posts = []
    monkeypatch.setattr("requests.post", lambda *_a, **_k: posts.append(1) or _response(401, {"code": "authFailed"}))

    async def run():
        adapter = _adapter(dt)
        assert await adapter.connect() is False
        await adapter.disconnect()
        return adapter

    adapter = asyncio.run(run())
    assert adapter._fatal_error_code == "dingtalk_auth_failed" and adapter._fatal_error_retryable is False
    assert "401" in adapter._fatal_error_message and "authFailed" in adapter._fatal_error_message
    assert posts == [1]  # retrying a refused secret helps nobody


def test_a_bot_that_was_up_stops_after_repeated_refusals_but_not_one(dt, stream, monkeypatch):
    refusals = dt._CREDENTIAL_REFUSALS_FATAL
    offline, refused = ConnectionError("network is down"), _response(401, {"code": "authFailed"})

    async def run(replies, stop_after):
        """Answer the handshakes with *replies*, then stay offline; returns once it stopped or *stop_after* tries."""
        posts = []

        def post(*_args, **_kwargs):
            posts.append(1)
            reply = replies[len(posts) - 1] if len(posts) <= len(replies) else offline
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr("requests.post", post)
        adapter = _adapter(dt)
        adapter.set_fatal_error_handler(AsyncMock())
        assert await adapter.connect() is True
        await async_wait_until(lambda: adapter._stream_task.done() or len(posts) >= stop_after)
        stopped = adapter._stream_task.done()
        await adapter.disconnect()
        return adapter, stopped, len(posts)

    # Offline at start, then the secret turns out to be refused every time.
    adapter, stopped, tries = asyncio.run(run([offline] + [refused] * 50, 50))
    assert stopped and tries == 1 + refusals
    assert adapter._fatal_error_code == "dingtalk_auth_failed" and adapter._fatal_error_retryable is False
    adapter._fatal_error_handler.assert_awaited_once()  # the gateway hears about it, so the page does too

    # Refusals that do not follow each other are passing trouble.
    adapter, stopped, _ = asyncio.run(run([offline] + ([refused] * (refusals - 1) + [offline]) * 2, 2 * refusals + 3))
    assert not stopped and not adapter.has_fatal_error
    adapter._fatal_error_handler.assert_not_awaited()


@pytest.mark.parametrize("clean_close", [True, False])
def test_sockets_cut_right_after_opening_back_off(dt, monkeypatch, clean_close):
    """A proxy that lets the handshake through and then cuts the socket must not be retried every 2 seconds."""
    async def run(lived):
        clock, delays = [1000.0], []
        monkeypatch.setattr(dt, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
        adapter = _adapter(dt)
        adapter._stream_settled.set()
        adapter._running = True

        async def start():
            adapter._on_stream_open()
            clock[0] += lived
            if len(delays) >= 7 or clock[0] > 1000 + 20 * lived:
                adapter._running = False
            if not clean_close:
                raise OSError("connection reset")

        async def sleep(delay):
            delays.append(delay)

        adapter._stream_client = SimpleNamespace(start=start)
        monkeypatch.setattr(dt.asyncio, "sleep", sleep)
        await adapter._run_stream_loop()
        return delays

    assert asyncio.run(run(1.0))[:6] == [2, 5, 10, 30, 60, 60]
    # One that lived is a new outage, or DingTalk's routine recycling: start over.
    assert set(asyncio.run(run(dt._STABLE_CONNECTION_S + 1))) == (set() if clean_close else {2})


def test_unreachable_dingtalk_reports_retrying_and_keeps_trying(dt, stream, monkeypatch):
    posts = []

    def post(*_args, **_kwargs):
        posts.append(1)
        raise ConnectionError("network is down")

    monkeypatch.setattr("requests.post", post)

    async def run():
        adapter = _adapter(dt)
        assert await adapter.connect() is True  # stays registered; it recovers by itself
        assert adapter.send_path_degraded is True
        assert {s["platform_state"] for s in adapter.states} == {"retrying"}
        assert "network is down" in adapter.states[-1]["error_message"]
        await async_wait_until(lambda: len(posts) >= 3)
        await adapter.disconnect()

    asyncio.run(run())


def test_socks_only_system_proxy_does_not_break_the_socket(stream, monkeypatch):
    pytest.importorskip("websockets")
    assert callable(stream._proxy_lookup())  # the installed websockets still has it
    monkeypatch.setattr(stream.importlib.util, "find_spec", lambda _name: None)  # as in the frozen runtime
    monkeypatch.setattr(stream, "_proxy_lookup", lambda: lambda _uri: "socks5h://127.0.0.1:7890")
    monkeypatch.setattr(stream, "getproxies", lambda: {"https": "http://127.0.0.1:7890"})
    assert stream.websocket_proxy_options("wss://x.dingtalk.com/c") == {"proxy": "http://127.0.0.1:7890"}
    monkeypatch.setattr(stream, "getproxies", dict)
    assert stream.websocket_proxy_options("wss://x.dingtalk.com/c") == {"proxy": None}
    monkeypatch.setattr(stream, "_proxy_lookup", lambda: lambda _uri: "http://127.0.0.1:7890")
    assert stream.websocket_proxy_options("wss://x.dingtalk.com/c") == {}


# --- telling the truth about sends -------------------------------------------------------------------------------


def _http(status=200, body=None):
    return SimpleNamespace(status_code=status, text=json.dumps(body or {}), content=b"x", json=lambda: body or {})


def test_errcode_in_a_200_is_a_failure_and_falls_back_to_the_robot_api(dt):
    async def run(staff_known):
        adapter = _adapter(dt)
        adapter._session_webhooks["cid"] = (WEBHOOK, 0)
        adapter._http_client = SimpleNamespace(post=AsyncMock(side_effect=lambda url, **_k: (
            _http(body={"errcode": 310000, "errmsg": "session expired"}) if "sendBySession" in url
            else _http(body={"processQueryKey": "k"}))))
        adapter._get_access_token = AsyncMock(return_value="token")
        if staff_known:
            adapter._remember_staff_id("cid", OWNER_STAFF, is_group=False)
        return await adapter.send("cid", "hello")

    refused = asyncio.run(run(False))
    assert refused.success is False and "310000" in refused.error
    delivered = asyncio.run(run(True))
    assert delivered.success is True and delivered.message_id == "k"


def test_flow_controlled_recipient_is_not_reported_as_delivered(dt):
    async def run():
        adapter = _adapter(dt)
        adapter._http_client = SimpleNamespace(post=AsyncMock(return_value=_http(
            body={"processQueryKey": "k", "flowControlledStaffIdList": [OWNER_STAFF]})))
        adapter._get_access_token = AsyncMock(return_value="token")
        adapter._remember_staff_id("cid", OWNER_STAFF, is_group=False)
        return await adapter._robot_message("cid", "sampleMarkdown", {"text": "x"})

    assert asyncio.run(run()).success is False


def test_each_undelivered_image_is_reported_to_the_user(dt, tmp_path):
    good, bad = tmp_path / "good.png", tmp_path / "bad.png"
    good.write_bytes(b"x")
    bad.write_bytes(b"x")

    async def run():
        adapter = _adapter(dt)
        adapter.send_image_file = AsyncMock(side_effect=lambda **kw: dt.SendResult(
            success="good" in kw["image_path"], error=None if "good" in kw["image_path"] else "upload rejected"))
        adapter._notify_media_delivery_failure = AsyncMock()
        mixed = await adapter.send_multiple_images("cid", [(f"file://{good}", ""), (f"file://{bad}", "")])
        notified = [call.args[1] for call in adapter._notify_media_delivery_failure.await_args_list]
        failed = await adapter.send_multiple_images("cid", [(f"file://{bad}", "")])
        return mixed, notified, failed

    mixed, notified, failed = asyncio.run(run())
    assert mixed.success is True and len(notified) == 1 and notified[0].endswith("bad.png")
    assert failed.success is False


@pytest.mark.parametrize("error", ["ConnectError", "ProxyError"])
def test_connection_failure_retries_once_on_a_new_http_client(dt, monkeypatch, error):
    async def run():
        adapter = _adapter(dt)
        stale = SimpleNamespace(post=AsyncMock(side_effect=getattr(dt.httpx, error)("proxy is gone")), aclose=AsyncMock())
        fresh = SimpleNamespace(post=AsyncMock(return_value=_http()), aclose=AsyncMock())
        adapter._http_client = stale
        adapter._create_http_client = lambda: fresh
        result = await adapter.send("cid", "hello", metadata={"session_webhook": WEBHOOK})
        stale.aclose.assert_awaited_once()
        assert adapter._http_client is fresh and fresh.post.await_count == 1
        return result

    assert asyncio.run(run()).success is True


def test_errors_never_carry_the_session_token(dt):
    assert "SECRET" not in dt._redact_access_token(f"cannot reach {WEBHOOK}&x=1")


# --- inbound content ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("replied, text", [
    ({"msgType": "text", "content": {"text": "原文"}}, "原文"),
    ({"msgType": "richText", "content": {"richText": [{"text": "a"}, {"text": "b"}]}}, "a b"),
    ({"msgType": "file", "content": {"fileName": "报告.pdf"}}, "[文件] 报告.pdf"),
    ({"msgType": "picture", "content": {"downloadCode": "c"}}, "[图片]"),
    ({"msgType": "interactiveCard"}, "[钉钉没有提供被引用消息的内容]"),
])
@pytest.mark.parametrize("key", ["text", "content"])
def test_quoted_message_reaches_the_event(dt, replied, text, key):
    inbound = load_mirror_plugin("dingtalk", "inbound")
    quote = inbound.extract_quote({"chatbotUserId": "bot", key: {
        "isReplyMsg": True, "repliedMsg": {"msgId": "q1", "senderId": "bot", **replied}}})
    [event] = asyncio.run(_receive(_adapter(dt), _message(hermes_quote=quote)))
    assert (event.reply_to_text, event.reply_to_message_id, event.reply_to_is_own_message) == (text, "q1", True)


def test_plain_message_has_no_quote(dt):
    inbound = load_mirror_plugin("dingtalk", "inbound")
    assert inbound.extract_quote({"text": {"content": "hi"}}) == {}
    assert inbound.extract_quote({"text": "hi", "content": None}) == {}


def test_video_message_is_not_dropped(dt):
    from gateway.platforms.event import MessageType

    video = _message("", message_type="video", text=None, extensions={"content": {"downloadCode": "v", "videoType": "mp4"}})
    [event] = asyncio.run(_receive(_adapter(dt), video))
    assert event.message_type == MessageType.VIDEO
    assert (event.media_urls, event.media_types) == (["v"], ["video/mp4"])


def test_a_failed_download_never_logs_the_signed_url(dt, monkeypatch, caplog):
    httpx = pytest.importorskip("httpx")
    url = "https://files.dingtalk.example/a.png?Expires=1&Signature=TOPSECRET"

    def run(answer):
        caplog.clear()
        monkeypatch.setattr("utils.url_safety.is_safe_url", lambda _url: True)
        monkeypatch.setattr("utils.url_safety.create_ssrf_safe_async_client",
                            lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        asyncio.run(_adapter(dt)._cache_media_locally([url], ["image"], SimpleNamespace(extensions={})))
        return "\n".join(record.getMessage() for record in caplog.records if record.name == dt.logger.name)

    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    refused = run(lambda _request: httpx.Response(403))
    assert "HTTP 403 from files.dingtalk.example" in refused and "TOPSECRET" not in refused
    offline = run(broken)
    assert "ConnectError from files.dingtalk.example" in offline and "TOPSECRET" not in offline


def test_dashboard_metadata_and_exported_env_schema(dt):
    import hermes_yaml as yaml
    from gateway.platform_registry import PlatformEntry
    from hermes_cli.config import _manifest_env_info
    from hermes_cli.web_routers.messaging import _messaging_platform_payload
    from hermes_cli.web_server_messaging import _build_catalog_entry
    from tests.cn_plugin_mirror.conftest import mirror_plugin_dir

    kwargs = load_mirror_plugin("dingtalk", "register").platform_kwargs()
    assert kwargs["dashboard_required_env"] == ("DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET")
    for key in ("DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET", "DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"):
        assert key in kwargs["dashboard_env_vars"]

    manifest = yaml.safe_load((mirror_plugin_dir("dingtalk") / "plugin.yaml").read_text(encoding="utf-8"))
    env_table = _manifest_env_info([("dingtalk", manifest)])
    assert "DINGTALK_ALLOW_ALL_USERS" in env_table
    entry = PlatformEntry(source="plugin", **kwargs)
    card = _build_catalog_entry("dingtalk", entry, env_table)
    by_key = {item["key"]: item for item in _messaging_platform_payload(card, {}, None)["env_vars"]}

    assert by_key["DINGTALK_CLIENT_ID"]["required"] is True
    assert by_key["DINGTALK_CLIENT_SECRET"]["required"] is True
    assert by_key["DINGTALK_CLIENT_SECRET"]["is_password"] is True
    assert {"DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"} <= set(by_key)
