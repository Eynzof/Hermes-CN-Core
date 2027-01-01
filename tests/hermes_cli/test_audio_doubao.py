"""Authenticated Desktop voice API, two isolated profiles and offline vendor transports."""

import asyncio
import base64
import gzip
import io
import json
import struct
import wave
from contextlib import asynccontextmanager

import httpx
import pytest
from starlette.testclient import TestClient

from hermes_cli import web_server

KEY_NAME = "VOLCENGINE_VOICE_API_KEY"
KEY = "test-private-speech-key"
TOKEN = "test-private-speech-value"
APP_ID = "test-speech-app"
API = "/api/audio/"
MODE = "doubao-live"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from agent import secret_scope
    from tui_gateway import launch_profile_policy
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    monkeypatch.setattr(launch_profile_policy, "_snapshot", None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for key in (KEY_NAME, "VOLCENGINE_VOICE_APP_ID", "VOLCENGINE_VOICE_ACCESS_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    b = tmp_path / "profiles" / "b"
    b.mkdir(parents=True)
    (b / ".env").write_text(f"VOLCENGINE_VOICE_APP_ID={APP_ID}\nVOLCENGINE_VOICE_ACCESS_TOKEN={TOKEN}\n")
    (b / "config.yaml").write_text(
        "voice:\n  voice_chat_mode: volcengine\n  greeting: false\n  doubao_live:\n    speaker: test-live\n"
        "stt:\n  provider: doubao\n  streaming: true\n  cloud_trim_silence: false\n"
        "tts:\n  provider: volcengine\n  doubao:\n    speaker: test-tts\n"
    )
    c = TestClient(web_server.app)
    c.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    return c


def test_credential_registration_and_profile_isolation(client):
    mine = client.get(API + "voice-live/status").json()
    theirs = client.get(API + "voice-live/status?profile=b").json()
    assert not mine["engines"][MODE]["available"]
    assert theirs["mode"] == MODE and theirs["available"]
    assert theirs["voice"] == "test-live"
    assert theirs["engines"][MODE]["capabilities"]["interrupt"]
    assert client.post(API + "voice-live/session", json={"engine": MODE}).status_code == 503
    config = client.get(API + "voice-config?profile=b").json()
    assert config["stt"]["streaming"] and config["stt"]["streaming_conversation"]
    assert config["stt"]["mode"] == config["tts"]["mode"] == "relay"
    env = client.get("/api/env?profile=b").json()
    for key in ("VOLCENGINE_VOICE_APP_ID", "VOLCENGINE_VOICE_ACCESS_TOKEN"):
        assert env[key]["is_set"] and env[key]["is_password"] and not env[key]["custom"]
    assert TOKEN not in json.dumps([mine, theirs, config, env])


def test_probe_missing_and_no_arbitrary_endpoints(client):
    result = client.post(API + "probe", json={"provider": "volcengine"}).json()
    assert result == {"provider": "doubao", "ok": False, "latency_ms": 0, "detail": "missing_credentials"}
    response = client.post(API + "probe", json={"provider": "other"})
    assert response.status_code == 422
    assert client.post(API + "probe", json={"provider": "doubao", "url": "http://localhost"}).status_code == 422


def _event(event, sid, data):
    raw = isinstance(data, bytes)
    payload = data if raw else json.dumps(data).encode()
    return (struct.pack(">BBBBII", 17, 180 if raw else 148, 0 if raw else 16, 0, event, len(sid))
            + sid + struct.pack(">I", len(payload)) + payload)


class Dialogue:
    def __init__(self):
        self.events = asyncio.Queue()
        self.sent = []
        self.pcm = []
        self.closed = False

    async def send(self, frame):
        event, size = struct.unpack(">II", frame[4:12])
        self.sent.append(event)
        if event == 1:
            self.events.put_nowait(_event(50, b"connect", {}))
        elif event == 100:
            self.sid = frame[12:12 + size]
            self.start = json.loads(frame[16 + size:])
            self.events.put_nowait(_event(150, self.sid, {"dialog_id": "dialog"}))
        else:
            self.respond(event, frame[16 + size:])

    def respond(self, event, data):
        if event == 200:
            self.pcm.append(data)
            self.emit(450, {"question_id": "q"})
            self.emit(451, {"results": [{"text": "你好", "is_interim": False}]})
            self.emit(459, {})
            self.emit(550, {"content": "好", "reply_id": "r"})
            self.emit(350, {"question_id": "q", "reply_id": "r"})
            self.emit(352, b"\x01\x00")
        elif event == 300:
            self.emit(352, b"\x02\x00")
            self.emit(359, {})

    def emit(self, event, data):
        self.events.put_nowait(_event(event, self.sid, data))

    async def recv(self):
        return await self.events.get()


@pytest.fixture
def vendor(monkeypatch):
    from speech.voice.doubao import transport
    server = Dialogue()

    @asynccontextmanager
    async def dial(url, **kwargs):
        assert url.endswith("/api/v3/realtime/dialogue")
        assert kwargs["additional_headers"]["X-Api-Access-Key"] == TOKEN
        try:
            yield server
        finally:
            server.closed = True

    monkeypatch.setattr(transport, "_Connect", dial)
    return server


def test_session_audio_mute_interrupt_and_hangup(client, vendor):
    response = client.post(API + "voice-live/session?profile=b", json={"engine": "doubao"})
    assert response.status_code == 200 and TOKEN not in response.text
    session = response.json()
    assert session["engine"] == MODE
    assert session["transport"]["type"] == "websocket"
    path = session["transport"]["url"] + "&profile=b&token=" + web_server._SESSION_TOKEN
    with client.websocket_connect(path) as ws:
        ws.send_json({"session_id": session["session_id"]})
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "mute", "muted": True})
        assert ws.receive_json()["muted"]
        ws.send_bytes(b"x" * 640)
        ws.send_json({"type": "mute", "muted": False})
        assert not ws.receive_json()["muted"]
        ws.send_bytes(b"y" * 640)
        assert ws.receive_json()["type"] == "listening"
        assert ws.receive_json() == {"type": "transcript", "role": "user", "text": "你好", "final": True}
        assert ws.receive_json()["type"] == "thinking"
        assert ws.receive_json() == {"type": "transcript", "role": "assistant", "text": "好", "final": False}
        assert ws.receive_bytes() == b"\x01\x00"
        ws.send_json({"type": "interrupt"})
        assert ws.receive_json()["type"] == "interrupted"
        ws.send_json({"type": "stop"})
        assert ws.receive_json()["type"] == "end"
    assert vendor.start["tts"]["speaker"] == "test-live"
    assert vendor.start["tts"]["audio_config"]["format"] == "pcm_s16le"
    assert vendor.pcm == [b"y" * 640]
    assert vendor.sent == [1, 100, 200, 102, 2] and vendor.closed
    with client.websocket_connect(path) as ws:
        ws.send_json({"session_id": session["session_id"]})
        assert ws.receive_json()["type"] == "error"


def test_probe_opens_and_cleans_up(client, vendor):
    body = client.post(API + "probe?profile=b", json={"provider": "volcengine", "capability": "live"}).json()
    assert body["ok"] and body["provider"] == "doubao" and body["latency_ms"] >= 0
    assert vendor.sent == [1, 100, 102, 2] and vendor.closed


def test_live_probe_classifies_rejected_session(client, vendor, caplog):
    vendor.events.put_nowait(_event(51, b"connect", {"code": 45000030, "message": TOKEN}))
    reply = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": "live"})
    assert not reply.json()["ok"] and reply.json()["detail"] == "resource_not_granted"
    assert TOKEN not in reply.text + caplog.text
    assert vendor.closed


@pytest.mark.parametrize("exc, detail", [(TimeoutError(TOKEN), "timeout"), (OSError(TOKEN), "connection_failed")])
def test_probe_sanitizes_failures(client, monkeypatch, exc, detail, caplog):
    from speech.voice.doubao import transport

    def refuse(*args, **kwargs):
        raise exc

    monkeypatch.setattr(transport, "_Connect", refuse)
    response = client.post(API + "probe?profile=b", json={"provider": "doubao"})
    assert response.status_code == 200 and response.json()["detail"] == detail
    assert TOKEN not in response.text + caplog.text


def test_live_preview_is_wav_and_closes(client, vendor):
    answer = client.post(API + "speak?profile=b", json={"provider": MODE, "speaker": "demo", "text": "你好"})
    assert answer.json()["data_url"].startswith("data:audio/wav;base64,")
    assert vendor.start["tts"]["speaker"] == "demo"
    assert vendor.sent == [1, 100, 300, 102, 2] and vendor.closed


def test_tts_speak_preview_and_stream(client, monkeypatch):
    seen = []

    def reply(request):
        assert request.headers["X-Api-App-Id"] == APP_ID
        assert request.headers["X-Api-Access-Key"] == TOKEN
        assert request.url.path == "/api/v3/tts/unidirectional/sse"
        params = json.loads(request.content)["req_params"]
        seen.append((params["speaker"], params["audio_params"]["format"]))
        return httpx.Response(200, text='data: {"code":0,"data":"YWI="}\n\ndata: {"code":20000000}\n\n')

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: reply(request))
    for options in ({"provider": "doubao", "speaker": "preview"}, {}):
        answer = client.post(API + "speak?profile=b", json={"text": "好", **options})
        assert answer.json()["data_url"] == "data:audio/mpeg;base64,YWI=", answer.text
    with client.websocket_connect(API + "speak-stream?profile=b&token=" + web_server._SESSION_TOKEN) as ws:
        ws.send_json({"text": "你好", "done": True})
        assert ws.receive_json() == {"type": "start", "sample_rate": 24000, "channels": 1}
        assert ws.receive_bytes() == b"ab"
        assert ws.receive_json()["type"] == "end"
    assert seen == [("preview", "mp3"), ("test-tts", "mp3"), ("test-tts", "pcm")]


def test_upload_and_dictation(client, monkeypatch):
    from speech.voice.doubao import transport

    @asynccontextmanager
    async def dial(url, **kwargs):
        assert url.endswith("/sauc/bigmodel")
        assert kwargs["additional_headers"]["X-Api-App-Key"] == APP_ID
        events = asyncio.Queue()

        class Socket:
            async def send(self, frame):
                if frame[1] == 0x23:
                    raw = gzip.compress(b'{"result":{"text":"speech"}}')
                    events.put_nowait(struct.pack(">BBBBiI", 17, 147, 17, 0, -2, len(raw)) + raw)

            async def recv(self):
                return await events.get()

        yield Socket()

    monkeypatch.setattr(transport, "_Connect", dial)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"ab" * 1600)
    data = "data:audio/wav;base64," + base64.b64encode(buf.getvalue()).decode()
    answer = client.post(API + "transcribe?profile=b", json={"data_url": data})
    assert answer.json() == {"ok": True, "provider": "doubao", "transcript": "speech"}, answer.text
    with client.websocket_connect(API + "transcribe-stream?profile=b&token=" + web_server._SESSION_TOKEN) as ws:
        ws.send_json({"sample_rate": 16000})
        ws.send_bytes(b"ab" * 1600)
        ws.send_json({"eos": True})
        assert ws.receive_json() == {"type": "final", "transcript": "speech", "provider": "doubao"}


def test_config_and_credential_round_trip_never_exposes_token(client):
    key = "VOLCENGINE_VOICE_ACCESS_TOKEN"
    for name, value in (("VOLCENGINE_VOICE_APP_ID", APP_ID), (key, TOKEN)):
        answer = client.put("/api/env", json={"key": name, "value": value})
        assert answer.status_code == 200 and answer.json()["ok"]
    config = {"stt": {"provider": "doubao"}, "tts": {"provider": "doubao"},
              "voice": {"voice_chat_mode": MODE, "doubao_live": {"speaker": "preview"}}}
    assert client.put("/api/config", json={"config": config}).json()["ok"]
    for path in ("/api/config", "/api/config/schema", "/api/env", API + "voice-config", API + "voice-live/status"):
        response = client.get(path)
        assert response.status_code == 200 and TOKEN not in response.text
    fields = client.get("/api/config/schema").json()["fields"]
    for slug in ("stt.provider", "tts.provider"):
        assert "doubao" in fields[slug]["options"]
    mask = client.get("/api/env").json()[key]["redacted_value"]
    assert mask.startswith("«redacted:")
    assert client.put("/api/env", json={"key": key, "value": mask}).status_code == 400
    assert client.get(API + "voice-live/status").json()["voice"] == "preview"
    assert client.request("DELETE", "/api/env", json={"key": key}).json()["ok"]
    assert not client.get(API + "voice-live/status").json()["available"]


def test_api_key_lifecycle_and_profile_isolation(client, caplog):
    endpoint = "/api/env"
    assert not client.get(endpoint).json()[KEY_NAME]["is_set"]
    saved = client.put(endpoint, json={"key": KEY_NAME, "value": KEY})
    assert saved.json()["ok"] and KEY not in saved.text
    listed = client.get(endpoint)
    info = listed.json()[KEY_NAME]
    assert info["is_set"] and info["is_password"] and not info["custom"]
    assert info["redacted_value"].startswith("«redacted:")
    assert client.put(endpoint, json={"key": KEY_NAME, "value": info["redacted_value"]}).status_code == 400
    status = client.get(API + "voice-live/status")
    engine = status.json()["engines"][MODE]
    assert engine["available"] and engine["auth_mode"] == "api_key"
    assert client.get(API + "voice-live/status?profile=b").json()["engines"][MODE]["auth_mode"] == "app_token"
    assert not client.get(endpoint + "?profile=b").json()[KEY_NAME]["is_set"]
    assert client.post(endpoint + "/reveal?profile=b", json={"key": KEY_NAME}).status_code == 404
    assert client.post(endpoint + "/reveal", json={"key": KEY_NAME}).json()["value"] == KEY
    assert KEY not in listed.text + status.text + client.get(API + "voice-config").text + caplog.text
    assert client.request("DELETE", endpoint, json={"key": KEY_NAME}).json()["ok"]
    assert not client.get(endpoint).json()[KEY_NAME]["is_set"]
    assert not client.get(API + "voice-live/status").json()["engines"][MODE]["available"]


def test_clearing_saved_key_after_profile_activation_restores_legacy(client, monkeypatch, tmp_path):
    from tui_gateway import launch_profile_policy

    # The launch profile's .env was loaded into the process before the host served both profiles.
    monkeypatch.setenv(KEY_NAME, KEY)
    (tmp_path / ".env").write_text(
        f"{KEY_NAME}={KEY}\nVOLCENGINE_VOICE_APP_ID={APP_ID}\nVOLCENGINE_VOICE_ACCESS_TOKEN={TOKEN}\n")
    launch_profile_policy.activate_multi_profile_hosting()
    assert client.put("/api/env?profile=b", json={"key": KEY_NAME, "value": KEY}).json()["ok"]
    assert client.request("DELETE", "/api/env?profile=b", json={"key": KEY_NAME}).json()["ok"]
    status = API + "voice-live/status"
    assert client.get(status).json()["engines"][MODE]["auth_mode"] == "api_key"
    assert client.get(status + "?profile=b").json()["engines"][MODE]["auth_mode"] == "app_token"
    assert client.put("/api/env", json={"key": KEY_NAME, "value": "test-rotation"}).json()["ok"]
    assert client.request("DELETE", "/api/env", json={"key": KEY_NAME}).json()["ok"]
    assert client.get(status).json()["engines"][MODE]["auth_mode"] == "app_token"


def test_clearing_saved_key_preserves_distinct_launch_key(client, monkeypatch, tmp_path):
    from speech.voice.doubao import transport
    from tui_gateway import launch_profile_policy

    monkeypatch.setenv(KEY_NAME, "test-launch-key")
    (tmp_path / ".env").write_text(f"{KEY_NAME}={KEY}\n")
    launch_profile_policy.activate_multi_profile_hosting()
    monkeypatch.setenv(KEY_NAME, "unrelated-process-value")
    assert client.request("DELETE", "/api/env", json={"key": KEY_NAME}).json()["ok"]

    @asynccontextmanager
    async def dial(url, **kwargs):
        assert kwargs["additional_headers"]["x-api-key"] == "test-launch-key"
        yield Dialogue()

    monkeypatch.setattr(transport, "_Connect", dial)
    assert client.post(API + "probe", json={"provider": "doubao"}).json()["ok"]


@pytest.mark.parametrize("asr, tts", [
    ("volc.seedasr.sauc.duration", "seed-tts-2.0"),
    ("volc.seedasr.sauc.duration", "volc.seedtts.default"),
    ("volc.bigasr.sauc.duration", "volc.service_type.10029"),
])
def test_resource_options_and_profile_key_reach_vendor(client, monkeypatch, asr, tts):
    from unittest.mock import AsyncMock
    from speech.voice.doubao import transport

    fields = client.get("/api/config/schema").json()["fields"]
    assert "volc.speech.dialog" in fields["voice.doubao_live.resource_id"]["options"]
    assert asr in fields["stt.doubao.resource_id"]["options"]
    assert tts in fields["tts.doubao.resource_id"]["options"]
    assert client.put("/api/env?profile=b", json={"key": KEY_NAME, "value": KEY}).json()["ok"]
    assert client.post(API + "probe", json={"provider": "doubao"}).json()["detail"] == "missing_credentials"
    config = {"stt": {"doubao": {"resource_id": asr}}, "tts": {"doubao": {"resource_id": tts}}}
    assert client.put("/api/config?profile=b", json={"config": config}).json()["ok"]
    sent = []

    @asynccontextmanager
    async def dial(url, **kwargs):
        sent.append(kwargs["additional_headers"])
        if url == transport.STT_URL:
            server = AsyncMock()
            server.recv.return_value = bytes.fromhex("11 90 10 00 00000002 7b7d")
            yield server
        else:
            yield Dialogue()

    def reply(self, request):
        sent.append(request.headers)
        return httpx.Response(200, text='data: {"code":0,"data":"YWI="}\n\n')

    monkeypatch.setattr(transport, "_Connect", dial)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    for capability in ("live", "stt", "tts"):
        response = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": capability})
        assert response.json()["ok"] and KEY not in response.text
    assert [h["X-Api-Resource-Id"] for h in sent] == ["volc.speech.dialog", asr, tts]
    for headers in sent:
        assert headers["x-api-key"] == KEY
        assert "X-Api-App-Id" not in headers and "X-Api-Access-Key" not in headers


@pytest.mark.parametrize("capability, status, body, detail", [
    ("live", 403, b'{"error":"[resource_id=volc.speech.dialog] requested resource not granted"}', "resource_not_granted"),
    ("stt", 403, b'{"code":45000030}', "resource_not_granted"),
    ("stt", 403, b"not granted", "resource_not_granted"),
    ("live", 401, b"Unauthorized: load grant: requested grant not found in SaaS storage", "access_denied"),
    ("stt", 401, b"not granted", "access_denied"),
    ("stt", 403, b"<html>forbidden</html>", "access_denied"),
    pytest.param("stt", 403, b"x" * 8192 + b"not granted", "access_denied", id="bounded-body"),
    ("live", 500, b"not granted", "connection_failed"),
])
def test_ws_probe_classifies_rejection(client, monkeypatch, caplog, capability, status, body, detail):
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response
    from speech.voice.doubao import transport

    def refuse(url, **kwargs):
        raise InvalidStatus(Response(status, "refused", Headers({"x-api-key": TOKEN}), body))

    monkeypatch.setattr(transport, "_Connect", refuse)
    reply = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": capability})
    assert not reply.json()["ok"] and reply.json()["detail"] == detail
    assert TOKEN not in reply.text + caplog.text
    assert "<html>" not in reply.text + caplog.text


@pytest.mark.parametrize("status, body, detail", [
    (200, 'data: {"code":45000030,"message":"<secret>"}', "resource_not_granted"),
    (200, 'data: {"code":"45000030"}', "resource_not_granted"),
    (200, 'data: {"code":123,"message":"requested resource not granted"}', "resource_not_granted"),
    (200, 'data: {"code":123,"message":"unknown"}', "connection_failed"),
    (403, '{"error":"[resource_id=volc.seedtts.default] requested resource not granted"}', "resource_not_granted"),
    (401, "Unauthorized", "access_denied"),
])
def test_tts_probe_classifies_rejection(client, monkeypatch, caplog, status, body, detail):
    def refuse(self, request):
        return httpx.Response(status, text=body.replace("<secret>", TOKEN) + "\n")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    reply = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": "tts"})
    assert not reply.json()["ok"] and reply.json()["detail"] == detail
    assert TOKEN not in reply.text + caplog.text


def test_tts_probe_stops_reading_forbidden_response(client, monkeypatch):
    def parts():
        yield b"x" * 8192
        pytest.fail("A forbidden response must only be inspected up to the error prefix")

    def refuse(self, request):
        return httpx.Response(403, content=parts())

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    reply = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": "tts"})
    assert reply.json()["detail"] == "access_denied"


@pytest.mark.parametrize("code, msg, detail", [
    (45000030, "unavailable", "resource_not_granted"),
    (42000000, "requested resource not granted", "resource_not_granted"),
    (42000000, "unknown", "connection_failed"),
])
def test_stt_probe_classifies_in_band_rejection(client, monkeypatch, code, msg, detail, caplog):
    from unittest.mock import AsyncMock
    from speech.voice.doubao import transport

    payload = json.dumps({"code": code, "message": f"{msg} {TOKEN}"}).encode()

    @asynccontextmanager
    async def dial(url, **kwargs):
        ws = AsyncMock()
        ws.recv.return_value = struct.pack(">BBBBI", 17, 144, 16, 0, len(payload)) + payload
        yield ws

    monkeypatch.setattr(transport, "_Connect", dial)
    reply = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": "stt"})
    assert not reply.json()["ok"] and reply.json()["detail"] == detail
    assert TOKEN not in reply.text + caplog.text


@pytest.mark.parametrize("field", ["access_token", "api_key"])
def test_probe_does_not_echo_rejected_secret(client, field):
    answer = client.post(API + "probe", json={"provider": "doubao", field: TOKEN})
    assert answer.status_code == 422
    assert TOKEN not in answer.text


def test_tts_probe_and_rejection(client, monkeypatch, caplog):
    def reply(request):
        assert request.headers["X-Api-Resource-Id"] == "custom.tts"
        assert json.loads(request.content)["req_params"]["speaker"] == "custom"
        return httpx.Response(403, text=TOKEN)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: reply(request))
    config = {"provider": "doubao", "resource_id": "custom.tts", "speaker": "custom"}
    answer = client.post(API + "probe?profile=b", json={**config, "capability": "tts"})
    assert not answer.json()["ok"] and answer.json()["detail"] == "access_denied"
    preview = client.post(API + "speak?profile=b", json={**config, "text": "你好"})
    assert preview.status_code == 502
    assert TOKEN not in answer.text + preview.text + caplog.text


def test_stt_probe_sends_no_audio(client, monkeypatch):
    from speech.voice.doubao import transport
    sent = []

    @asynccontextmanager
    async def dial(url, **kwargs):
        assert kwargs["additional_headers"]["X-Api-Resource-Id"] == "custom.asr"

        class Socket:
            async def send(self, frame):
                sent.append(frame[1])

            async def recv(self):
                return bytes.fromhex("11 90 10 00 00000002 7b7d")

        yield Socket()

    monkeypatch.setattr(transport, "_Connect", dial)
    result = client.post(API + "probe?profile=b", json={"provider": "doubao", "capability": "stt",
                                                     "resource_id": "custom.asr"})
    assert result.json()["ok"] and sent == [0x11]


def test_relay_ticket_is_profile_bound_and_requires_socket_auth(client, vendor):
    from starlette.websockets import WebSocketDisconnect
    session = client.post(API + "voice-live/session?profile=b", json={"engine": MODE}).json()
    url = session["transport"]["url"]
    with pytest.raises(WebSocketDisconnect) as refused, client.websocket_connect(url):
        pytest.fail("anonymous WebSocket")
    assert refused.value.code == 4401
    with client.websocket_connect(url + "&token=" + web_server._SESSION_TOKEN) as ws:
        ws.send_json({"session_id": session["session_id"]})
        assert ws.receive_json()["type"] == "error"
    assert not vendor.sent


def test_handshake_deadline_releases_connection(client, vendor, monkeypatch):
    old = vendor.send

    async def wait_on_session(frame):
        if struct.unpack(">I", frame[4:8])[0] == 100:
            raise TimeoutError(TOKEN)
        await old(frame)

    monkeypatch.setattr(vendor, "send", wait_on_session)
    reply = client.post(API + "probe?profile=b", json={"provider": "doubao"})
    assert reply.json()["detail"] == "timeout" and TOKEN not in reply.text
    assert vendor.sent == [1, 2] and vendor.closed
