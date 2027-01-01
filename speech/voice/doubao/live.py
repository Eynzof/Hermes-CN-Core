"""End-to-end speech relay for the Volcengine v3 realtime dialogue protocol.

The native audio grant authenticates the socket. Its first frame selects a short-lived,
profile-bound call prepared through LiveEngine. The renderer never dials the vendor.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from websockets.exceptions import WebSocketException

from agent.voice_turn_route import voice_instructions
from hermes_cli.config_defaults_voice import DOUBAO_LIVE
from hermes_constants import hermes_home_key
from speech.voice.doubao import transport
from speech.voice.doubao.protocol import Frame, SpeechError, decode, dialog_frame, rejection
from speech.voice.live_policy import MissingLiveCredential, greeting_text, history_brief
from utils.env import is_truthy_value

if TYPE_CHECKING:
    from speech.voice.live_engines import LiveSessionRequest

MODE = "doubao-live"
URL = "/api/audio/transcribe-stream?purpose=doubao-live"
_OUTPUT_RATE = 24000
AUDIO = {"format": "pcm_s16le", "input_sample_rate": 16000, "output_sample_rate": _OUTPUT_RATE, "channels": 1}
_CALL_TTL = 60
_OPEN_TIMEOUT = 10
_IDLE_TIMEOUT = 120


@dataclass(frozen=True)
class Call:
    speaker: str
    resource: str
    model: str
    role: str
    barge_in: bool
    greeting: str

    def start(self) -> dict:
        return {
            "asr": {"extra": {}},
            "tts": {"speaker": self.speaker, "audio_config": {
                "format": AUDIO["format"], "sample_rate": AUDIO["output_sample_rate"], "channel": 1}},
            "dialog": {"bot_name": "Hermes", "system_role": self.role,
                       "extra": {"model": self.model, "input_mod": "keep_alive"}},
        }


def settings(voice: dict, *, speaker=None, model=None, history=None, resource=None) -> Call:
    raw = voice.get("doubao_live")
    section = raw if isinstance(raw, dict) else {}
    # This wire has no client function calls. Never promise a tool action that
    # the model cannot delegate. Share the profile's instructions and history.
    role = "\n".join(filter(None, [
        "You are Hermes, a helpful voice assistant. Reply naturally in the speaker's language. "
        "You cannot use tools or perform actions in this voice call.",
        voice_instructions(voice), str(section.get("instructions") or ""), history_brief(history),
    ]))
    return Call(
        str(speaker or section.get("speaker") or DOUBAO_LIVE["speaker"]),
        str(resource or section.get("resource_id") or DOUBAO_LIVE["resource_id"]),
        str(model or section.get("model") or DOUBAO_LIVE["model"]),
        role[:4000], is_truthy_value(voice.get("barge_in"), default=True), greeting_text(voice),
    )


def status(voice: dict) -> dict:
    call = settings(voice)
    auth_mode = transport.auth_mode()
    ready = auth_mode is not None
    return {
        "available": ready, "reason": None if ready else transport.MISSING,
        "source": "Volcengine speech" if ready else None, "auth": "api_key",
        "credentials": {"subscription": False, "api_key": ready}, "auth_mode": auth_mode,
        "model": call.model, "voice": call.speaker, "resource_id": call.resource,
        "capabilities": {"audio": AUDIO, "relay": True, "transcripts": True, "mute": True,
                         "interrupt": True, "barge_in": call.barge_in, "tools": False},
    }


# Never retain credentials or open upstream sockets for abandoned REST calls.
_pending: dict[tuple[str, str], tuple[float, Call]] = {}
_lock = threading.Lock()


def create_session(req: LiveSessionRequest, voice: dict) -> dict:
    if not transport.available():
        raise MissingLiveCredential(transport.MISSING)
    if len(req.voice or "") > 128 or len(req.model or "") > 128:
        raise ValueError("Invalid Doubao speaker or model")
    call = settings(voice, speaker=req.voice, model=req.model, history=req.history)
    ident = uuid.uuid4().hex
    now = time.monotonic()
    key = hermes_home_key(), ident
    with _lock:
        for old, (expiry, _) in list(_pending.items()):
            if expiry <= now:
                del _pending[old]
        if len(_pending) >= 128:
            del _pending[next(iter(_pending))]
        _pending[key] = now + _CALL_TTL, call
    return {"session_id": ident, "expires_in": _CALL_TTL, "model": call.model, "voice": call.speaker,
            "transport": {"type": "websocket", "url": URL, **AUDIO}}


def _take_call(first: dict) -> Call:
    key = hermes_home_key(), str(first.get("session_id") or "")
    with _lock:
        item = _pending.pop(key, None)
    if item is None or time.monotonic() >= item[0]:
        raise SpeechError("Invalid or expired Doubao voice session")
    return item[1]


async def _receive(ws, session_id: str = "") -> Frame:
    frame = decode(await ws.recv())
    if frame.event in {51, 153, 599}:
        raise rejection("Doubao dialogue rejected", frame.payload)
    if not frame.event or (session_id and frame.session_id != session_id):
        raise SpeechError("Invalid Doubao dialogue event")
    return frame


@contextlib.asynccontextmanager
async def dialogue(call: Call):
    """Finish even when the client disconnects, an event fails, or the deadline expires."""
    auth = transport.headers("live", call.resource)
    async with transport.open_socket(transport.LIVE_URL, auth) as ws:
        sid = str(uuid.uuid4())
        opened = started = False
        try:
            async with asyncio.timeout(_OPEN_TIMEOUT):
                await ws.send(dialog_frame(1))
                if (await _receive(ws)).event != 50:
                    raise SpeechError("Doubao connection refused")
                opened = True
                await ws.send(dialog_frame(100, sid, call.start()))
                if (await _receive(ws, sid)).event != 150:
                    raise SpeechError("Doubao session refused")
                started = True
            yield ws, sid
        finally:
            with contextlib.suppress(TimeoutError, OSError, WebSocketException):
                async with asyncio.timeout(1):
                    if started:
                        await ws.send(dialog_frame(102, sid))
                    if opened:
                        await ws.send(dialog_frame(2))


async def preview(call: Call, text: str) -> bytes:
    """Dialogue speakers and synthesis speakers are separate catalogs. Preview via SayHello."""
    audio = io.BytesIO()
    async with asyncio.timeout(20), dialogue(call) as (ws, sid):
        await ws.send(dialog_frame(300, sid, {"content": text}))
        with wave.open(audio, "wb") as out:
            out.setparams((1, 2, _OUTPUT_RATE, 0, "NONE", ""))
            while True:
                frame = await _receive(ws, sid)
                if frame.event == 352:
                    out.writeframesraw(frame.payload)
                    if audio.tell() > 4 * 1024 * 1024:
                        raise SpeechError("Doubao preview too large")
                elif frame.event == 359 and out.tell():
                    break  # close patches the WAV header before getvalue()
                elif frame.event in (152, 359):
                    raise SpeechError("Empty Doubao preview")

    return audio.getvalue()


class Relay:
    def __init__(self, client, ws, sid: str, call: Call):
        self.client, self.ws, self.sid, self.call = client, ws, sid, call
        self.muted = self.playing = self.interrupted = False
        self.discard_sentence = False
        self.question = self.answer = self.question_id = ""
        self.pending = bytearray()

    async def interrupt(self) -> None:
        # Event 515 is for push-to-talk only. In keep_alive mode, the server
        # handles VAD. Flush client playback now and discard the old turn's tail.
        self.playing = False
        self.interrupted = self.discard_sentence = True
        self.answer = ""
        await self.client.send_json({"type": "interrupted"})

    async def microphone(self, pcm: bytes) -> None:
        if self.muted or (self.playing and not self.call.barge_in):
            return
        if len(pcm) % 2 or len(pcm) > 32000:
            raise SpeechError("Invalid PCM frame")
        self.pending.extend(pcm)
        while len(self.pending) >= 640:
            await self.ws.send(dialog_frame(200, self.sid, bytes(self.pending[:640])))
            del self.pending[:640]

    async def from_client(self) -> None:
        while True:
            message = await asyncio.wait_for(self.client.receive(), _IDLE_TIMEOUT)
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                await self.microphone(message["bytes"])
                continue
            control = json.loads(message["text"])
            action = control.get("type") if isinstance(control, dict) else ""
            if action == "stop":
                return
            if action == "interrupt":
                await self.interrupt()
            elif action == "mute" and isinstance(control.get("muted"), bool):
                self.muted = control["muted"]
                self.pending.clear()
                await self.client.send_json({"type": "mute", "muted": self.muted})
            else:
                raise SpeechError("Invalid voice control")

    async def transcript(self, role: str, text: str, final: bool) -> None:
        if text:
            await self.client.send_json({"type": "transcript", "role": role, "text": text, "final": final})

    async def recognition(self, event: int, data: dict) -> None:
        if event == 450:
            self.question_id = data.get("question_id") or ""
            if self.playing or self.answer:
                await self.interrupt()
            await self.client.send_json({"type": "listening"})
        elif event == 451:
            for result in data.get("results") or []:
                if not isinstance(result, dict):
                    raise SpeechError("Invalid Doubao transcript")
                self.question = str(result.get("text") or "")
                final = not result.get("is_interim", True)
                await self.transcript("user", self.question, final)
                if final:
                    self.question = ""
        else:
            await self.transcript("user", self.question, True)
            self.question = ""
            self.interrupted = False
            await self.client.send_json({"type": "thinking"})

    async def from_vendor(self) -> None:
        while True:
            frame = await asyncio.wait_for(_receive(self.ws, self.sid), _IDLE_TIMEOUT)
            event = frame.event
            if event == 152:
                return
            if event == 352:
                if not self.interrupted and not self.discard_sentence:
                    self.playing = True
                    await self.client.send_bytes(frame.payload)
                continue
            data = frame.json()
            if event in (450, 451, 459):
                await self.recognition(event, data)
                continue
            stale = bool(self.question_id and data.get("question_id", self.question_id) != self.question_id)
            if event == 350:
                # Only the sentence header carries a question ID. Its following
                # audio-only packets inherit that verdict until the next header.
                self.discard_sentence = self.interrupted or stale
            if self.interrupted or stale:
                continue
            if event == 550:
                self.answer += str(data.get("content") or "")
                await self.transcript("assistant", self.answer, False)
            elif event == 559:
                await self.transcript("assistant", self.answer, True)
                self.answer = ""
            elif event == 359:
                self.playing = False
                await self.client.send_json({"type": "listening"})

    async def run(self) -> None:
        await self.client.send_json({"type": "ready", **AUDIO})
        if self.call.greeting:
            await self.ws.send(dialog_frame(300, self.sid, {"content": self.call.greeting}))
        tasks = [asyncio.create_task(self.from_client()), asyncio.create_task(self.from_vendor())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def relay(client) -> None:
    first = await asyncio.wait_for(client.receive_json(), _OPEN_TIMEOUT)
    call = _take_call(first if isinstance(first, dict) else {})
    async with dialogue(call) as (ws, sid):
        await Relay(client, ws, sid, call).run()
    await client.send_json({"type": "end"})
