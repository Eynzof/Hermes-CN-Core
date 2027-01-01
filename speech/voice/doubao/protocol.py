"""Volcengine v3 dialogue events and streaming ASR (SAUC) packets, network byte order."""

from __future__ import annotations

import gzip
import json
import re
import struct
import zlib
from dataclasses import dataclass
from typing import Any, Literal

MAX_FRAME = 2 << 20
ERROR_PREFIX = 4096
FailureDetail = Literal["connection_failed", "access_denied", "resource_not_granted"]
_GRANT_ERROR = re.compile(r"\b(?:not granted|45000030)\b", re.IGNORECASE)


class SpeechError(RuntimeError):
    """Safe for the relay and log. Do not include headers or upstream response text."""

    def __init__(self, message: str, *, detail: FailureDetail = "connection_failed"):
        super().__init__(message)
        self.detail = detail


def _grant_marker(value: object) -> bool:
    if isinstance(value, (bytes, bytearray)):
        value = value[:ERROR_PREFIX].decode("utf-8", errors="replace")
    return isinstance(value, str) and bool(_GRANT_ERROR.search(value[:ERROR_PREFIX]))


def rejection(message: str, payload: object, *, code: int | str | None = None) -> SpeechError:
    """Discard vendor content. In structured events inspect only error fields, never transcripts."""
    if isinstance(payload, dict):
        code = payload.get("code")
        denied = any(_grant_marker(payload.get(key)) for key in ("message", "error", "msg"))
    else:
        denied = _grant_marker(payload)
    if code in (45000030, "45000030") or denied:
        return SpeechError("Doubao resource not granted", detail="resource_not_granted")
    if code in (401, 403, "401", "403"):
        return SpeechError(message, detail="access_denied")
    return SpeechError(message)


def http_error(status: int, body: object = None) -> SpeechError:
    return rejection(f"Doubao refused HTTP {status}", body if status == 403 else None, code=status)


@dataclass(frozen=True)
class Frame:
    event: int
    session_id: str
    final: bool
    payload: bytes

    def json(self) -> dict[str, Any]:
        try:
            value = json.loads(self.payload)
        except (ValueError, RecursionError):
            raise SpeechError("Invalid Doubao JSON") from None
        if not isinstance(value, dict):
            raise SpeechError("Invalid Doubao JSON")
        return value


def _block(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _encode(payload: dict | bytes) -> bytes:
    return payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()


def dialog_frame(event: int, session_id: str = "", payload: dict | bytes | None = None) -> bytes:
    header = b"\x11\x24\x00\x00" if isinstance(payload, bytes) else b"\x11\x14\x10\x00"
    session = _block(session_id.encode()) if session_id else b""
    return header + struct.pack(">I", event) + session + _block(_encode({} if payload is None else payload))


def sauc_frame(payload: dict | bytes, sequence: int) -> bytes:
    """The configuration is packet 1. A negative audio sequence marks the last packet."""
    mode = 0x23 if sequence < 0 else 0x21
    header = bytes((0x11, mode, 1, 0)) if isinstance(payload, bytes) else b"\x11\x11\x11\x00"
    return header + struct.pack(">i", sequence) + _block(gzip.compress(_encode(payload), compresslevel=1))


def _inflate(data: bytes) -> bytes:
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        result = decoder.decompress(data, MAX_FRAME + 1)
    except zlib.error:
        raise SpeechError("Invalid Doubao compression") from None
    if not decoder.eof or decoder.unused_data or len(result) > MAX_FRAME:
        raise SpeechError("Invalid Doubao compressed frame")
    return result


def decode(raw: bytes | str) -> Frame:
    """Parse one server packet. Never pass error payloads or partial frames to a client."""
    if not isinstance(raw, bytes) or not 8 <= len(raw) <= MAX_FRAME or raw[0] >> 4 != 1:
        raise SpeechError("Invalid Doubao frame")
    pos = (raw[0] & 15) * 4
    kind, flags = divmod(raw[1], 16)
    serializer, compression = divmod(raw[2], 16)
    if pos < 4 or kind not in (9, 11, 15) or flags > 7 or serializer > 1 or compression > 1:
        raise SpeechError("Invalid Doubao header")

    def number() -> int:
        nonlocal pos
        if pos + 4 > len(raw):
            raise SpeechError("Truncated Doubao frame")
        pos += 4
        return int.from_bytes(raw[pos - 4:pos], "big", signed=True)

    def block() -> bytes:
        nonlocal pos
        size = number()
        if size < 0 or pos + size > len(raw):
            raise SpeechError("Invalid Doubao block size")
        pos += size
        return raw[pos - size:pos]

    if kind == 15:
        code = number()
        payload = block()
        raise rejection("Doubao request rejected", _inflate(payload) if compression else payload, code=code)

    sequence = number() if flags & 1 else 0
    event = number() if flags & 4 else 0
    session_id = ""
    payload = block()
    if event and (event >= 100 or pos < len(raw)):
        # Connection events can omit their connection ID. Session events always have one.
        try:
            session_id = payload.decode("utf-8")
        except UnicodeError:
            raise SpeechError("Invalid Doubao session ID") from None
        payload = block()
    if pos != len(raw):
        raise SpeechError("Unexpected Doubao frame length")
    return Frame(event, session_id, bool(flags & 2) or sequence < 0,
                 _inflate(payload) if compression else payload)
