"""Wire-level tests use independent vendor frames, never a real speech account."""

import asyncio
import gzip
import json
import struct
from contextlib import asynccontextmanager

import pytest
from hypothesis import given, strategies as st


def _reply(text, seq=1):
    data = gzip.compress(json.dumps({"result": {"text": text}}).encode())
    return struct.pack(">BBBBiI", 17, 147 if seq < 0 else 145, 17, 0, seq, len(data)) + data


@given(st.binary(max_size=1024), st.integers(min_value=1, max_value=2**31 - 1))
def test_sauc_audio_negative_sequence_and_size(pcm, sequence):
    from speech.voice.doubao.protocol import sauc_frame
    frame = sauc_frame(pcm, -sequence)
    assert frame[:4] == b"\x11\x23\x01\x00"
    assert struct.unpack(">iI", frame[4:12]) == (-sequence, len(frame) - 12)
    assert gzip.decompress(frame[12:]) == pcm


def test_live_wire_and_sauc_final():
    from speech.voice.doubao.protocol import decode, dialog_frame
    assert dialog_frame(1) == bytes.fromhex("11 14 10 00 00000001 00000002 7b7d")
    assert dialog_frame(200, "a", b"ab") == bytes.fromhex("11 24 00 00 000000c8 00000001 61 00000002 6162")
    assert decode(_reply("你", -2)).final
    assert decode(_reply("你")).json()["result"]["text"] == "你"
    assert not decode(_reply("你")).final
    # A server connection event may omit the optional connect id.
    assert decode(bytes.fromhex("11 94 10 00 00000032 00000002 7b7d")).event == 50


@pytest.mark.parametrize("bad", [
    b"", b"wrong", _reply("abc")[:-1], _reply("abc") + b"extra",
    bytes.fromhex("11 90 11 00 00000002 7b7d"),
    bytes.fromhex("11 94 10 00 00000096 000000ff"),
    bytes.fromhex("11 f0 10 00 00000009 00000005") + b"token",
])
def test_invalid_frame_does_not_reflect_payload(bad):
    from speech.voice.doubao.protocol import decode, SpeechError
    with pytest.raises(SpeechError) as exc:
        decode(bad)
    assert "token" not in str(exc.value)


@pytest.mark.parametrize("code, msg", [(45000030, b"private"), (40000000, b"requested resource not granted private")])
def test_sauc_error_frame_is_sanitized(code, msg):
    from speech.voice.doubao.protocol import SpeechError, decode

    payload = gzip.compress(msg)
    frame = struct.pack(">BBBBII", 17, 240, 17, 0, code, len(payload)) + payload
    with pytest.raises(SpeechError, match="^Doubao resource not granted$"):
        decode(frame)


@pytest.mark.parametrize("legacy", [False, True], ids=["key-only", "both"])
def test_api_key_headers_take_precedence(monkeypatch, legacy):
    from speech.voice.doubao import transport

    monkeypatch.setenv("VOLCENGINE_VOICE_API_KEY", "test-api-key")
    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", "test-app" if legacy else "")
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", "test-token" if legacy else "")
    monkeypatch.setattr(transport.uuid, "uuid4", lambda: "request")
    assert transport.available()
    auth = {"x-api-key": "test-api-key", "X-Api-Resource-Id": "resource"}
    assert transport.headers("live", "resource") == {
        **auth, "X-Api-App-Key": "PlgvMymc7f3tQnJ6", "X-Api-Connect-Id": "request",
    }
    assert transport.headers("stt", "resource") == {
        **auth, "X-Api-Sequence": "-1", "X-Api-Request-Id": "request", "X-Api-Connect-Id": "request",
    }
    assert transport.headers("tts", "resource") == {**auth, "X-Api-Request-Id": "request"}


@pytest.mark.parametrize("key", [" key", "key ", "key\n", "key\tvalue", "key\x7f", "密钥", " "])
def test_invalid_api_key_never_falls_back(monkeypatch, key):
    from speech.voice.doubao import transport

    monkeypatch.setenv("VOLCENGINE_VOICE_API_KEY", key)
    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", "test-app")
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", "test-token")
    with pytest.raises(ValueError, match="^Invalid Doubao credentials$"):
        transport.headers("live", "resource")


@pytest.mark.parametrize("app, token", [("", ""), ("test-app", ""), ("", "test-token")])
def test_missing_credentials_names_both_options(monkeypatch, app, token):
    from speech.voice.doubao import transport
    from speech.voice.live_policy import MissingLiveCredential

    monkeypatch.setenv("VOLCENGINE_VOICE_API_KEY", "")
    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", app)
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", token)
    assert not transport.available()
    with pytest.raises(MissingLiveCredential, match="VOLCENGINE_VOICE_API_KEY.*or.*APP_ID.*ACCESS_TOKEN"):
        transport.headers("stt", "resource")


def test_headers_are_specific_to_each_api(monkeypatch):
    from speech.voice.doubao import transport

    monkeypatch.setenv("VOLCENGINE_VOICE_API_KEY", "")
    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", "test-app")
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(transport.uuid, "uuid4", lambda: "request")
    assert transport.available()
    auth = {"X-Api-Access-Key": "test-token", "X-Api-Resource-Id": "resource"}
    assert transport.headers("live", "resource") == {
        **auth, "X-Api-App-Id": "test-app", "X-Api-App-Key": "PlgvMymc7f3tQnJ6", "X-Api-Connect-Id": "request",
    }
    assert transport.headers("stt", "resource") == {
        **auth, "X-Api-App-Key": "test-app", "X-Api-Sequence": "-1",
        "X-Api-Request-Id": "request", "X-Api-Connect-Id": "request",
    }
    assert transport.headers("tts", "resource") == {
        **auth, "X-Api-App-Id": "test-app", "X-Api-Request-Id": "request",
    }
    with pytest.raises(ValueError):
        transport.headers("live", "id\r\nextra")


@pytest.mark.asyncio
async def test_websocket_proxy_and_mandatory_loopback_bypass(monkeypatch):
    from speech.voice.doubao import transport
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://127.0.0.1:9991")
    for name in ("NO_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    proxies = []

    @asynccontextmanager
    async def dial(url, **kwargs):
        proxies.append(kwargs["proxy"])
        yield object()

    monkeypatch.setattr(transport, "_Connect", dial)
    for host in ("openspeech.bytedance.com", "127.0.0.1", "[::1]", "localhost"):
        async with transport.open_socket(f"wss://{host}/test", {}):
            pass
    assert proxies == ["http://127.0.0.1:9991", None, None, None]
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "invalid")
    from agent.network_proxy import ProxyConfigurationError
    with pytest.raises(ProxyConfigurationError, match="proxy"):
        async with transport.open_socket("wss://openspeech.bytedance.com/test", {}):
            pytest.fail("invalid managed proxy must not fall back to direct")


class RecognitionServer:
    def __init__(self):
        self.sent = []
        self.closed = False
        self.events = asyncio.Queue()

    async def send(self, data):
        self.sent.append(data)
        if data[1] == 0x21:
            self.events.put_nowait(_reply("你"))
        elif data[1] == 0x23:
            self.events.put_nowait(_reply("你好", -3))

    async def recv(self):
        return await self.events.get()


def test_streaming_dictation_reaches_sauc_and_finalizes(monkeypatch):
    from speech.transcription.streaming import open_streaming_session
    from speech.voice.doubao import transport
    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", "test-app")
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", "test-token")
    server = RecognitionServer()

    @asynccontextmanager
    async def dial(url, **kwargs):
        assert "/api/v3/sauc/bigmodel" in url
        assert kwargs["additional_headers"]["X-Api-Resource-Id"] == "custom.resource"
        try:
            yield server
        finally:
            server.closed = True

    monkeypatch.setattr(transport, "_Connect", dial)
    partials = []
    session = open_streaming_session(partials.append, {
        "provider": "volcengine", "streaming": True, "doubao": {"resource_id": "custom.resource"},
    })
    assert session is not None
    session.set_input_rate(48000)
    session.push_audio(b"\x01\x00" * 12000)
    result = session.finalize(5)
    assert result["success"] and result["transcript"] == "你好" and result["provider"] == "doubao"
    assert partials[0] == "你"
    config, *audio = server.sent
    assert config[:4] == b"\x11\x11\x11\x00"
    assert json.loads(gzip.decompress(config[12:]))["audio"]["rate"] == 16000
    assert audio[-1][1] == 0x23
    assert b"".join(gzip.decompress(packet[12:]) for packet in audio) == b"\x01\x00" * 4000
    assert server.closed


def test_bounded_decompression():
    from speech.voice.doubao.protocol import MAX_FRAME, SpeechError, decode
    oversized = gzip.compress(bytes(MAX_FRAME + 1))
    with pytest.raises(SpeechError):
        decode(struct.pack(">BBBBI", 17, 144, 17, 0, len(oversized)) + oversized)


@pytest.mark.asyncio
async def test_barge_in_discards_old_audio_until_next_answer():
    from speech.voice.doubao import live
    from speech.voice.doubao.protocol import Frame
    from unittest.mock import AsyncMock, patch
    client = AsyncMock()
    relay = live.Relay(client, None, "call", live.settings({"barge_in": True}))
    relay.playing = True
    events = [
        Frame(450, "call", False, b'{"question_id":"new"}'),
        Frame(352, "call", False, b"stale"),
        Frame(459, "call", False, b"{}"),
        Frame(350, "call", False, b'{"question_id":"old"}'),
        Frame(352, "call", False, b"stale2"),
        Frame(350, "call", False, b'{"question_id":"new"}'),
        Frame(352, "call", False, b"fresh"),
        Frame(152, "call", False, b"{}"),
    ]
    with patch.object(live, "_receive", side_effect=events):
        await relay.from_vendor()
    client.send_bytes.assert_awaited_once_with(b"fresh")
    assert client.send_json.await_args_list[0].args == ({"type": "interrupted"},)


@pytest.mark.asyncio
async def test_socks_dial_does_not_rediscover_system_proxy(monkeypatch):
    import socks
    from unittest.mock import MagicMock
    from speech.voice.doubao import transport
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(socks, "socksocket", lambda: sock)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "socks5h://127.0.0.1:9091")

    @asynccontextmanager
    async def dial(url, **kwargs):
        assert kwargs["proxy"] is None and kwargs["sock"] is sock
        yield object()

    monkeypatch.setattr(transport, "_Connect", dial)
    async with transport.open_socket(transport.LIVE_URL, {}):
        sock.connect.assert_called_once_with(("openspeech.bytedance.com", 443))
        assert sock.set_proxy.call_args.kwargs["rdns"]
    sock.__exit__.assert_called_once()


@pytest.mark.asyncio
async def test_real_wss_upgrade_and_tls_loopback_bypass(monkeypatch, tmp_path):
    from websockets.asyncio.server import serve
    from tests.agent.test_network_proxy_transports import _tls
    from speech.voice.doubao import transport
    from speech.voice.doubao.protocol import decode, dialog_frame

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://127.0.0.1:1")
    received = []

    async def vendor(ws):
        received.append((ws.request.headers["X-Api-Resource-Id"], await ws.recv()))
        await ws.send(bytes.fromhex("11 94 10 00 00000032 00000002 7b7d"))

    async with serve(vendor, "127.0.0.1", 0, ssl=_tls(tmp_path, monkeypatch)) as server:
        port = server.sockets[0].getsockname()[1]
        async with transport.open_socket(f"wss://127.0.0.1:{port}/dialogue", {"X-Api-Resource-Id": "local"}) as ws:
            await ws.send(dialog_frame(1))
            assert decode(await ws.recv()).event == 50
    assert received == [("local", dialog_frame(1))]


def test_real_tts_transport_uses_managed_proxy_and_never_forwards_on_redirect(monkeypatch):
    from speech.synthesis.doubao import synthesize
    from speech.voice.doubao import transport
    from speech.voice.doubao.protocol import SpeechError
    from tests.agent.network_proxy_fixtures import isolate, listener

    isolate(monkeypatch)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", "test-app")
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", "test-token")
    with listener(403) as (dest, direct), listener(302, redirect_to=f"http://127.0.0.1:{dest}/next") as (port, proxied):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(transport, "TTS_URL", "http://origin.invalid/speak")
        with pytest.raises(SpeechError):
            list(synthesize("你好", {}, "mp3"))
        assert proxied == [("http://origin.invalid/speak", None)] and not direct


def test_synthesis_rejects_incomplete_stream(monkeypatch):
    import httpx
    from speech.synthesis.doubao import synthesize
    from speech.voice.doubao.protocol import SpeechError

    monkeypatch.setenv("VOLCENGINE_VOICE_APP_ID", "test-app")
    monkeypatch.setenv("VOLCENGINE_VOICE_ACCESS_TOKEN", "test-token")
    stream = 'event: 352\ndata: {"code":0,"data":"YWI="}\n\n'
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: httpx.Response(200, text=stream))
    with pytest.raises(SpeechError, match="Incomplete"):
        list(synthesize("你好", {}, "mp3"))
