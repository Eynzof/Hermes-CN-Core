"""CN fork (P-088 / P-102): history-content normalization for persisted session messages.

The desktop renders ``GET /api/sessions/{id}/messages`` directly; internal markers (model-switch
notices, image pre-analysis stubs) are stripped so they never surface as user content.
"""

from __future__ import annotations

import re
from typing import Any

_METADATA_MODEL_SWITCH_PREFIXES = (
    "[System: The active model for this chat has changed to",
    "[Note: model was just switched",
)
_MODEL_SWITCH_MARKER_END = "about what model/provider is active.]"
_IMAGE_METADATA_RE = re.compile(
    r"^\[The user attached an image[\s\S]*?\]\n?"
    r"\[(?:If you need a closer look, use |You can examine it with )"
    r"vision_analyze (?:with |using )?image_url: [^\]\n]+\]",
    re.MULTILINE,
)


def strip_leading_model_switch_marker(text: str) -> str:
    """Return what follows a leading model-switch marker ("" when nothing)."""
    end = text.find(_MODEL_SWITCH_MARKER_END)
    if end >= 0:
        return text[end + len(_MODEL_SWITCH_MARKER_END):].strip()
    end = text.find("]\n")
    if end >= 0:
        return text[end + 1:].strip()
    return ""


def normalize_message_content(content: Any) -> Any:
    """Strip internal metadata prefixes from persisted message content.

    Returns None for metadata-only messages (to be dropped entirely), or the
    original/clean content for normal messages.
    CN fork (P-102, Desktop #739): multimodal user rows are stored as
    ``\\x00json:[...]`` and come back from ``SessionDB`` as a list of parts. Calling
    ``.strip()`` on that list made ``GET /api/sessions/{id}/messages`` return 500 for the
    whole session. Normalize each text part instead and pass any other non-string
    content through unchanged.
    """
    if not content:
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                text = normalize_message_content(part["text"])
                if not text:
                    continue
                if text != part["text"]:
                    part = {**part, "text": text}
            parts.append(part)
        return parts or None
    if not isinstance(content, str):
        return content
    stripped = content.strip()
    # Check for model-switch markers
    for prefix in _METADATA_MODEL_SWITCH_PREFIXES:
        if stripped.startswith(prefix):
            # CN fork (P-088): before the fix, the alternation repair merged the marker and
            # the next user ask into one row ("marker\n\nask"). Show the ask instead of
            # dropping the user's message with it.
            remainder = strip_leading_model_switch_marker(stripped)
            return remainder or None
    # Check for image pre-analysis metadata
    if _IMAGE_METADATA_RE.match(stripped):
        return None  # drop entirely
    return content


def normalize_session_messages(messages: list[dict]) -> list[dict]:
    """Strip metadata prefixes from a session's persisted rows (user rows only).

    A row whose content is metadata-only is dropped. A merged marker+ask row (a
    ``display_kind == "model_switch"`` row whose content changed) loses that display kind:
    what is left is the user's own message, not a timeline marker.
    """
    normalized = []
    for msg in messages:
        if msg.get("role") == "user" and msg.get("content"):
            content = normalize_message_content(msg["content"])
            if content is None:
                continue
            if content != msg["content"] and msg.get("display_kind") == "model_switch":
                msg = {**msg, "display_kind": None}
            msg = {**msg, "content": content}
        normalized.append(msg)
    return normalized
