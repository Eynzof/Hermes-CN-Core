"""Shared ``turn.phase`` display-text and payload helpers (P-096 / P-208).

Kept side-effect-free so both ``tui_gateway/server.py`` and canonical
``gateway/local_viewer_events.py`` can build identical ``turn.phase`` payloads
without importing the stdio sidecar.
"""

from __future__ import annotations

import time
from typing import Any

PHASE_LABELS: dict[str, str] = {
    "connecting": "连接模型中",
    "waiting_first_token": "等待首个 token",
    "streaming": "正在生成",
    "compacting": "上下文压缩中",
}


def format_phase_text(phase: str, info: dict[str, Any]) -> str:
    """Format a user-facing Chinese label for a ``turn.phase`` event."""
    if phase == "retrying":
        n = info.get("attempt")
        reason = str(info.get("reason") or "").strip()
        head = f"重试第 {n} 次" if n else "重试中"
        wait = info.get("retry_in_s")
        tail = f"，{wait:g} 秒后" if isinstance(wait, (int, float)) and wait > 0 else ""
        return f"{head}（{reason}）{tail}" if reason else f"{head}{tail}"
    if phase == "rate_limited":
        wait = info.get("retry_in_s")
        if isinstance(wait, (int, float)) and wait > 0:
            return f"被限流，{wait:g} 秒后重试"
        return "被限流，稍后重试"
    return PHASE_LABELS.get(phase, phase)


def build_turn_phase_payload(phase: str, info: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the wire payload for ``turn.phase``."""
    meta = dict(info or {})
    return {**meta, "phase": phase, "text": format_phase_text(phase, meta), "at": time.time()}
