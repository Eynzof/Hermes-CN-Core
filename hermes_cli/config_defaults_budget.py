"""Default config blocks for token_budget and file_tools (pure data)."""

from __future__ import annotations

from typing import Any

TOKEN_BUDGET_DEFAULTS: dict[str, Any] = {
    "result_tokens": 12000,
    "turn_tokens": 48000,
    "preview_head_tokens": 500,
    "preview_tail_tokens": 300,
    "mcp_result_tokens": 8000,
    "capture_bytes": 5000000,
    "window_result_pct": 0.06,
    "window_turn_pct": 0.24,
    "per_tool": {"skill_view": 24000},
}

FILE_TOOLS_DEFAULTS: dict[str, Any] = {
    "patch_diff_mode": "compact",
}

__all__ = ["FILE_TOOLS_DEFAULTS", "TOKEN_BUDGET_DEFAULTS"]
