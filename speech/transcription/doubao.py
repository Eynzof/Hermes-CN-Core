"""Doubao SAUC. Live dictation and uploaded recordings share one streaming recognizer."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import tempfile
import wave
from pathlib import Path

from hermes_cli.config_defaults_voice import DOUBAO_STT
from speech.transcription.audio import _find_ffmpeg_binary, _run_quiet
from speech.transcription.settings import _error_result, _get_stt_section, _ok_result
from speech.transcription.streaming import INPUT_RATE, StreamingSession
from speech.voice.doubao import transport
from speech.voice.doubao.protocol import Frame, SpeechError, decode, rejection, sauc_frame

_PACKET_BYTES = INPUT_RATE * 2 // 5  # 200 ms of mono s16le


def initial_request() -> bytes:
    return sauc_frame({
        "user": {"uid": "hermes"},
        "audio": {"format": "pcm", "codec": "raw", "rate": INPUT_RATE, "bits": 16, "channel": 1},
        "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True, "result_type": "full"},
    }, 1)


def recognition_result(frame: Frame) -> dict:
    data = frame.json()
    if data.get("code") not in (None, 0, 1000, 20000000) or data.get("error"):
        raise rejection("Doubao recognition failed", data)
    return data


class DoubaoSession(StreamingSession):
    provider = "doubao"

    def __init__(self, section, on_partial=None):
        super().__init__(on_partial)
        self.resource = str(section.get("resource_id") or DOUBAO_STT["resource_id"])

    def _session(self) -> dict:
        try:
            return asyncio.run(self._exchange())
        except TimeoutError:
            return self._error("Doubao transcription timed out")
        except (SpeechError, ValueError) as exc:
            return self._error(str(exc))

    async def _exchange(self) -> dict:
        async with transport.open_socket(transport.STT_URL, transport.headers("stt", self.resource)) as ws:
            await ws.send(initial_request())
            reader = asyncio.create_task(self._receive(ws))
            try:
                await self._send(ws, reader)
                if self._cancelled.is_set():
                    return self._error("cancelled")
                return await asyncio.wait_for(reader, timeout=18)
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)

    async def _send(self, ws, reader) -> None:
        seq = 2
        pending = bytearray()
        while not (self._cancelled.is_set() or reader.done()):
            chunk = self._take_audio(False)
            if chunk == b"":
                chunk = await asyncio.to_thread(self._take_audio, True, 0.1)
            if self._cancelled.is_set() or reader.done():
                return
            if chunk is None:
                await ws.send(sauc_frame(bytes(pending), -seq))
                return
            pending.extend(chunk)
            # Keep the tail for the negative packet, even on an exact packet boundary.
            while len(pending) > _PACKET_BYTES:
                await ws.send(sauc_frame(bytes(pending[:_PACKET_BYTES]), seq))
                del pending[:_PACKET_BYTES]
                seq += 1
                await asyncio.sleep(0)  # receive partials even during a fast file upload

    async def _receive(self, ws) -> dict:
        while True:
            frame = decode(await asyncio.wait_for(ws.recv(), timeout=60))
            data = recognition_result(frame)
            result = data.get("result")
            text = result.get("text") if isinstance(result, dict) else None
            if frame.final:
                return _ok_result(text.strip() if isinstance(text, str) else self._partial, self.provider)
            if isinstance(text, str):
                self._set_partial(text)


def _upload(path: str, section: dict) -> dict:
    with wave.open(path, "rb") as audio:
        if not 8000 <= audio.getframerate() <= 96000:
            raise wave.Error("Unsupported recording rate")
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2:
            raise wave.Error("Expected mono PCM16")
        session = DoubaoSession(section)
        session.set_input_rate(audio.getframerate())
        session.start()
        try:
            while chunk := audio.readframes(8192):
                session.push_audio(chunk)
            return session.finalize(timeout=60)
        finally:
            session.cancel()


def _transcribe_doubao(file_path: str, model: str, *, language=None, prompt=None) -> dict:
    # The bidirectional endpoint auto-detects language. Only the non-streaming model
    # accepts a language hint. Do not force Whisper's inherited "en" on Chinese speech.
    from speech.transcription.transcriber import _load_stt_config  # health: allow PLC0415 -- handler registry cycle

    section = _get_stt_section(_load_stt_config(), "doubao")
    if Path(file_path).suffix.lower() == ".wav":
        with contextlib.suppress(wave.Error, EOFError):
            return _upload(file_path, section)
    ffmpeg = _find_ffmpeg_binary()
    if not ffmpeg:
        return _error_result("Doubao requires mono PCM16 WAV or ffmpeg", provider="doubao")
    with tempfile.TemporaryDirectory(prefix="hermes-sauc-") as work:
        path = str(Path(work) / "speech.wav")
        try:
            _run_quiet([ffmpeg, "-nostdin", "-protocol_whitelist", "file,pipe", "-i", file_path,
                        "-vn", "-ac", "1", "-ar", str(INPUT_RATE), "-c:a", "pcm_s16le", path], timeout=60)
            return _upload(path, section)
        except (subprocess.SubprocessError, OSError, wave.Error, EOFError):
            return _error_result("Could not decode audio for Doubao", provider="doubao")
