"""Pure session-preview shaping helpers shared across gateway and persistence layers."""

from __future__ import annotations

import re
from typing import Any

_UI_WORKSPACE_BLOCK_RE = re.compile(
    r"\[Hermes UI Workspace\][\s\S]*?\[/Hermes UI Workspace\]",
)


def strip_ui_workspace_blocks(text: Any) -> str:
    """Strip Desktop-injected ``[Hermes UI Workspace]...[/Hermes UI Workspace]`` blocks."""
    raw = str(text or "")
    if "[Hermes UI Workspace]" not in raw:
        return raw
    return _UI_WORKSPACE_BLOCK_RE.sub("", raw)


def format_message_preview(content: Any, *, max_chars: int = 80, ellipsis: str = "...") -> str:
    """Strip injected UI workspace blocks, collapse whitespace, and truncate to ``max_chars``."""
    text = " ".join(strip_ui_workspace_blocks(content).split()).strip()
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars] + ellipsis
    return text
