"""Volcengine V3 SSE synthesis. A request yields MP3 for files or 24 kHz PCM for playback."""

from __future__ import annotations

import base64
import json
from collections.abc import Generator, Iterator
from pathlib import Path

import httpx

from agent.httpx_clients import build_httpx_client
from agent.network_proxy import ProxyConfigurationError
from hermes_cli.config_defaults_voice import DOUBAO_TTS
from speech.command_provider import _get_provider_section
from speech.voice.doubao import transport
from speech.voice.doubao.protocol import ERROR_PREFIX, SpeechError, http_error, rejection

_MAX_AUDIO = 16 * 1024 * 1024


def _lines(response: httpx.Response) -> Iterator[bytes]:
    # Bound the wire too. iter_lines() alone may buffer an unterminated event forever.
    pending = b""
    received = 0
    for part in response.iter_bytes():
        received += len(part)
        if received > 2 * _MAX_AUDIO:
            raise SpeechError("Doubao response exceeds the size limit")
        lines = (pending + part).split(b"\n")
        pending = lines.pop()
        yield from lines
    if pending:
        yield pending


def _decode_stream(response: httpx.Response) -> Iterator[bytes]:
    size = 0
    for line in _lines(response):
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line[5:])
        if not isinstance(event, dict):
            raise SpeechError("Invalid Doubao synthesis event")
        if event.get("code") == 20000000:
            if size:
                return
            raise SpeechError("Empty Doubao synthesis")
        if event.get("code") != 0:
            raise rejection("Doubao synthesis rejected", event)
        if event.get("data"):
            chunk = base64.b64decode(event["data"], validate=True)
            size += len(chunk)
            if size > _MAX_AUDIO:
                raise SpeechError("Doubao audio exceeds the size limit")
            yield chunk
    raise SpeechError("Incomplete Doubao synthesis")


def synthesize(text: str, config: dict, fmt: str, *, timeout: float = 30) -> Generator[bytes, None, None]:
    section = _get_provider_section(config, "doubao")
    resource = str(section.get("resource_id") or DOUBAO_TTS["resource_id"])
    speaker = str(section.get("speaker") or DOUBAO_TTS["speaker"])
    speed = float(config.get("speed") or 1)
    params = {"format": fmt, "sample_rate": 24000, "speech_rate": round(100 * (min(2, max(0.5, speed)) - 1))}
    body = {"user": {"uid": "hermes"}, "namespace": "BidirectionalTTS",
            "req_params": {"text": text, "speaker": speaker, "audio_params": params}}
    auth = transport.headers("tts", resource)
    try:
        with build_httpx_client(base_url=transport.TTS_URL, timeout=timeout) as client:
            with client.stream("POST", transport.TTS_URL, headers=auth, json=body, follow_redirects=False) as response:
                if response.status_code != 200:
                    prefix = b""
                    if response.status_code == 403:
                        prefix = next(response.iter_bytes(chunk_size=ERROR_PREFIX), b"")
                    raise http_error(response.status_code, prefix)
                yield from _decode_stream(response)
    except ProxyConfigurationError:
        raise
    except httpx.TimeoutException:
        raise TimeoutError("Doubao synthesis timed out") from None
    except (httpx.HTTPError, OSError, ValueError, TypeError, RecursionError, ImportError):
        raise SpeechError("Doubao synthesis failed") from None


def _generate_doubao(text: str, output_path: str, tts_config: dict) -> str:
    # Write only after the terminal success event so truncated audio cannot be delivered.
    Path(output_path).write_bytes(b"".join(synthesize(text, tts_config, "mp3")))
    return output_path
