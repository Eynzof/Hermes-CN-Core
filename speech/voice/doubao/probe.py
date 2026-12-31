"""Bounded checks for the active profile. Only fixed destinations and sanitized outcomes."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

from agent.network_proxy import ProxyConfigurationError
from hermes_cli.config import load_config
from hermes_cli.config_defaults_voice import DOUBAO_STT
from speech.command_provider import _get_provider_section
from speech.synthesis.doubao import synthesize
from speech.transcription.doubao import initial_request
from speech.voice.doubao import live, transport
from speech.voice.doubao.protocol import SpeechError, decode


async def _live(voice: dict, resource: str, speaker: str) -> None:
    async with asyncio.timeout(10), live.dialogue(live.settings(voice, resource=resource, speaker=speaker)):
        return


async def _stt(section: dict) -> None:
    resource = section.get("resource_id") or DOUBAO_STT["resource_id"]
    async with asyncio.timeout(10), transport.open_socket(transport.STT_URL, transport.headers("stt", resource)) as ws:
        await ws.send(initial_request())
        frame = decode(await ws.recv())
        if frame.json().get("code") not in (None, 0, 1000, 20000000):
            raise SpeechError("Doubao recognition rejected")


def _config(kind: str, resource: str, speaker: str) -> dict:
    config = _get_provider_section(load_config(), kind)
    section = dict(_get_provider_section(config, "doubao"))
    if resource:
        section["resource_id"] = resource
    if speaker:
        section["speaker"] = speaker
    return {**config, "doubao": section}


def preview(mode: str, text: str, resource: str, speaker: str) -> tuple[bytes, str]:
    """Explicit Desktop auditions are independent of the configured reply provider."""
    if mode == live.MODE:
        call = live.settings(load_config().get("voice") or {}, speaker=speaker, resource=resource)
        return asyncio.run(live.preview(call, text)), "audio/wav"
    return b"".join(synthesize(text, _config("tts", resource, speaker), "mp3")), "audio/mpeg"


def probe(capability: str, resource: str, speaker: str) -> dict[str, Any]:
    if not transport.available():
        return {"ok": False, "provider": "doubao", "latency_ms": 0, "detail": "missing_credentials"}
    start = time.monotonic()
    try:
        if capability == "live":
            asyncio.run(_live(load_config().get("voice") or {}, resource, speaker))
        elif capability == "stt":
            asyncio.run(_stt(_config("stt", resource, "")["doubao"]))
        else:
            # TTS has no free handshake. Check the first audio chunk of a one-character request.
            with contextlib.closing(synthesize("好", _config("tts", resource, speaker), "pcm", timeout=8)) as stream:
                next(stream)
        detail = "ok"
    except TimeoutError:
        detail = "timeout"
    except ProxyConfigurationError:
        detail = "invalid_proxy"
    except SpeechError as exc:
        detail = "access_denied" if str(exc).endswith(("HTTP 401", "HTTP 403")) else "connection_failed"
    except (OSError, ValueError, TypeError):
        detail = "connection_failed"
    return {"ok": detail == "ok", "provider": "doubao", "latency_ms": round((time.monotonic() - start) * 1000),
            "detail": detail}
