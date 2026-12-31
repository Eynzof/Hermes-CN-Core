"""Pure session-preview shaping helpers shared across gateway and persistence layers."""

from __future__ import annotations

import re
from typing import Any

from persistence.conversation.messages import CONTENT_JSON_PREFIX
from session_rules.turns import decode_content, flatten_message_text

_UI_WORKSPACE_BLOCK_RE = re.compile(
    r"\[Hermes UI Workspace\][\s\S]*?\[/Hermes UI Workspace\]",
)


UI_IMAGE_START = "[Hermes UI Image]"
_ATTACHMENT_HINT = "[Image attached at:"
_SCREENSHOT_MARKERS = frozenset({
    "[screenshot]", "[screenshot detail=low]", "[screenshot detail=high]", "[screenshot detail=auto]",
})
# cli_stream_mixin and vision_message_prep optionally append a private lookup hint.
# An interrupted description has no closing marker and owns the rest of the message.
_UI_IMAGE_BLOCK_RE = re.compile(
    re.escape(UI_IMAGE_START) + r"\s+name=(?P<name>[^\r\n]*?)(?=[\r\n]| description:|\Z)"
    r".*?(?:\[/Hermes UI Image\]"
    r"(?:\r?\n\[If you need a closer look, use vision_analyze with image_url: [^\r\n]*\])?|\Z)",
    re.DOTALL,
)


def strip_ui_workspace_blocks(text: Any) -> str:
    """Strip Desktop-injected ``[Hermes UI Workspace]...[/Hermes UI Workspace]`` blocks."""
    raw = str(text or "")
    if "[Hermes UI Workspace]" not in raw:
        return raw
    return _UI_WORKSPACE_BLOCK_RE.sub("", raw)


def _is_attachment_tail(tail: str) -> bool:
    """After a local path, only remote hints and durable image markers may follow."""
    lines = iter(tail.rstrip().splitlines())
    path = next(lines, "")
    # Keep a hint quoted in prose. Bracket pairs can occur in a truncated filename.
    if not path.endswith("]") and path.count("]") > path.count("["):
        return False
    return all(line in _SCREENSHOT_MARKERS or (line.startswith("[Image attached: ") and line.endswith("]"))
               for line in lines)


def _strip_attachment_suffix(text: str) -> str:
    """Remove native path hints, including a cut final hint in SQLite's flattened preview."""
    if "[Image" not in text:
        return text
    # Short cuts are only identifiable after the native caption separator
    # (two newlines, flattened to spaces by SQLite).
    start = text.rfind("[Image", max(0, len(text) - len(_ATTACHMENT_HINT)))
    if start >= 0 and _ATTACHMENT_HINT.startswith(text[start:]) and (
            text.startswith("[Image attached", start) or text.endswith(("\n\n", "\r\n\r\n", "  "), 0, start)):
        text = text[:start]
    # Split once: a long line of repeated markers must never rescan the same tail.
    parts = text.split(_ATTACHMENT_HINT)
    while len(parts) > 1 and _is_attachment_tail(parts[-1]):
        parts.pop()
    return _ATTACHMENT_HINT.join(parts)


def visible_preview_text(content: Any) -> str:
    """Strip UI metadata before truncating. Never stringify an image part or its data URL."""
    decoded = decode_content(content)
    if isinstance(decoded, str) and decoded.startswith(CONTENT_JSON_PREFIX):
        return ""  # malformed structured cell
    if isinstance(decoded, str) and UI_IMAGE_START not in decoded and "[Image" not in decoded:
        return strip_ui_workspace_blocks(decoded)

    parts = decoded if isinstance(decoded, list) else [decoded]
    first_name = ""
    fallback = ""

    def remove_image(match: re.Match[str]) -> str:
        nonlocal first_name
        first_name = first_name or match["name"].strip() or "图片"
        return ""

    visible = []
    for part in parts:
        if isinstance(part, dict):
            kind = part.get("type")
            if kind in ("image", "image_url", "input_image"):
                fallback = "图片"
            if kind not in (None, "text", "input_text", "output_text"):
                continue
        raw = strip_ui_workspace_blocks(flatten_message_text([part]))
        text = _strip_attachment_suffix(raw)
        if text != raw:
            fallback = "图片"
        if text.lstrip().startswith("data:image/"):
            fallback = "图片"
            continue
        # A truncated block can consume only its own text part, never a later user part.
        if body := _UI_IMAGE_BLOCK_RE.sub(remove_image, text).strip():
            visible.append(body)
    return "\n".join(visible) or first_name or fallback


def format_message_preview(content: Any, *, max_chars: int = 80, ellipsis: str = "...") -> str:
    """Strip injected UI blocks, collapse whitespace, and truncate to ``max_chars``."""
    text = " ".join(visible_preview_text(content).split()).strip()
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars] + ellipsis
    return text
