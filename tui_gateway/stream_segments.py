"""Wire identity for one turn's streamed reply.

A turn's frames reach a client more than once on some roads: a reconnect replay that re-stamps
seqs, a superseded attempt that re-streams the segment it already sent, a second socket. Without an
identity the client can only append, so the copy paints beside the original (#144609, #128158).
Every ``message.start`` / ``message.delta`` / ``message.interim`` of a turn therefore carries the
turn's ``turn_id``; a delta adds its ``segment`` (how many interim seals came before it) and its
``offset`` inside that segment, an interim the ``segment`` it seals. A client upserts by that
identity and drops what it has already applied.

``offset`` counts UTF-16 code units, the unit a JavaScript string indexes in, so an emoji or other
astral character advances it by the same amount on both sides.
"""

from __future__ import annotations

import uuid
from typing import Any


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


class TurnSegments:
    """The segment cursor of one turn: created at ``message.start``, advanced by every delta and seal."""

    def __init__(self, *, keep_prefix: bool = False) -> None:
        self.keep_prefix = keep_prefix
        self.prefix = ""
        self.truncated = False
        self.turn_id = uuid.uuid4().hex
        self.segment = 0
        self.attempt: int | None = None
        self.offset = 0

    def start(self) -> dict[str, Any]:
        return {"turn_id": self.turn_id}

    def delta(self, text: Any, attempt: int | None = None) -> dict[str, Any]:
        # An IM retry replaces the failed prefix within the same turn and segment.
        if attempt is not None and attempt != self.attempt:
            self.attempt = attempt
            self.offset, self.prefix, self.truncated = 0, "", False
        stamp = {"turn_id": self.turn_id, "segment": self.segment, "offset": self.offset}
        if isinstance(text, str):
            self.offset += _utf16_len(text)
            if self.keep_prefix and not self.truncated:
                # At most 16 KiB of UTF-8, without splitting a code point. The cursor still
                # advances over the omitted suffix for JS replay deduplication.
                remaining = 4096 - len(self.prefix)
                self.prefix += text[:remaining]
                self.truncated = len(text) > remaining
        return stamp

    def seal(self) -> dict[str, Any]:
        stamp = {"turn_id": self.turn_id, "segment": self.segment}
        self.segment += 1
        self.offset, self.prefix, self.truncated = 0, "", False
        return stamp


#: Where a tui_gateway session holds its running prompt turn's cursor (set at turn start, dropped at
#: turn end): ``server._emit`` reads it, so every road that emits a turn's frames stamps them the same.
SESSION_KEY = "_turn_segments"


def stamp_reply_frame(segments: TurnSegments | None, event: str, payload: dict | None) -> dict | None:
    """``payload`` with ``segments``' identity when ``event`` is a reply frame; anything else unchanged.

    The one stamping rule for every emitter: tui_gateway's ``_emit`` (in-process turn, and the
    compute-host child whose frames the parent relays verbatim) and the session authority's
    ``TurnRunner``. It runs beneath the emit call, so a caller's frames are the same with and
    without turn isolation. A ``None`` delta (segment boundary) carries no text to dedupe.
    """
    if segments is None:
        return payload
    if event == "message.start":
        return {**(payload or {}), **segments.start()}
    if event == "message.interim" and payload is not None:
        return {**payload, **segments.seal()}
    if event == "message.delta" and payload is not None and isinstance(payload.get("text"), str):
        return {**payload, **segments.delta(payload["text"], payload.get("attempt"))}
    return payload


def stamp_session_frame(session: dict | None, event: str, payload: dict | None) -> dict | None:
    """:func:`stamp_reply_frame` with the cursor of the prompt turn ``session`` is running, if any."""
    return stamp_reply_frame((session or {}).get(SESSION_KEY), event, payload)
