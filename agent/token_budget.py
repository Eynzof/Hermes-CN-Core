"""Token-budget config reader (``token_budget:`` section; ``tool_budget:`` alias).

Kept outside ``tools/budget_config.py`` so the pure policy dataclass never reads
config itself; every config read goes through ``hermes_cli.config`` (the repo's
sanctioned loader). Explicit ``token_budget.*`` values win over legacy keys
(``tool_output.max_bytes``, ``tool_budget.mcp_result_size_chars``), which win over
window-scaled defaults.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from agent.model_metadata import CHARS_PER_TOKEN
from tools.budget_config import (
    DEFAULT_BUDGET,
    DEFAULT_CAPTURE_BYTES,
    DEFAULT_MCP_RESULT_TOKENS,
    DEFAULT_PER_TOOL,
    DEFAULT_PREVIEW_HEAD_TOKENS,
    DEFAULT_PREVIEW_TAIL_TOKENS,
    DEFAULT_RESULT_TOKENS,
    DEFAULT_TURN_TOKENS,
    DEFAULT_WINDOW_RESULT_PCT,
    DEFAULT_WINDOW_TURN_PCT,
    BudgetConfig,
    _MIN_RESULT_TOKENS,
    _MIN_TURN_TOKENS,
    budget_for_context_window,
)


def _defaults() -> dict[str, Any]:
    return {
        "result_tokens": DEFAULT_RESULT_TOKENS,
        "turn_tokens": DEFAULT_TURN_TOKENS,
        "preview_head_tokens": DEFAULT_PREVIEW_HEAD_TOKENS,
        "preview_tail_tokens": DEFAULT_PREVIEW_TAIL_TOKENS,
        "mcp_result_tokens": DEFAULT_MCP_RESULT_TOKENS,
        "capture_bytes": DEFAULT_CAPTURE_BYTES,
        "window_result_pct": DEFAULT_WINDOW_RESULT_PCT,
        "window_turn_pct": DEFAULT_WINDOW_TURN_PCT,
        "per_tool": dict(DEFAULT_PER_TOOL),
    }


def _positive_or_zero_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, parsed)


def _pct(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.001, min(1.0, parsed))


def _dict_section(mapping: Any, key: str) -> dict[str, Any]:
    if not isinstance(mapping, dict):
        return {}
    val = mapping.get(key)
    return val if isinstance(val, dict) else {}


def _legacy_max_bytes_override(merged_tool_out: dict[str, Any], raw_tool_out: dict[str, Any]) -> int | None:
    try:
        from hermes_cli.config_defaults import DEFAULT_CONFIG

        default_max_bytes = (DEFAULT_CONFIG.get("tool_output") or {}).get("max_bytes")
    except Exception:  # health: allow BLE001 -- defaults module optional; legacy max_bytes stays unset
        default_max_bytes = None
    if "max_bytes" not in raw_tool_out and (
        "max_bytes" not in merged_tool_out or merged_tool_out.get("max_bytes") == default_max_bytes
    ):
        return None
    try:
        candidate = int(raw_tool_out.get("max_bytes", merged_tool_out.get("max_bytes")))
        return candidate if candidate > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_per_tool(raw_per_tool: Any) -> dict[str, int]:
    merged = dict(DEFAULT_PER_TOOL)
    if not isinstance(raw_per_tool, dict):
        return merged
    for name, value in raw_per_tool.items():
        try:
            merged[str(name)] = int(value)
        except (TypeError, ValueError):
            continue
    return merged


def _resolve_field_sources(cfg: dict[str, Any], raw: Any) -> tuple[Any, Any, dict[str, Any], dict[str, Any]]:
    merged_tb = _dict_section(cfg, "token_budget")
    merged_tool_b = _dict_section(cfg, "tool_budget")
    merged_tool_out = _dict_section(cfg, "tool_output")
    raw_tb = _dict_section(raw, "token_budget")
    raw_tool_b = _dict_section(raw, "tool_budget")
    raw_tool_out = _dict_section(raw, "tool_output")
    defaults = _defaults()

    def _explicit(key: str) -> bool:
        if key in raw_tb or key in raw_tool_b:
            return True
        merged_val = merged_tb.get(key, merged_tool_b.get(key))
        return key in (set(merged_tb) | set(merged_tool_b)) and merged_val != defaults.get(key)

    def _value(key: str) -> Any:
        if key in merged_tb:
            return merged_tb[key]
        if key in merged_tool_b:
            return merged_tool_b[key]
        return defaults.get(key)

    return _explicit, _value, merged_tool_out, raw_tool_out


def load_token_budget(context_length: int | None) -> BudgetConfig:
    """Resolve the effective BudgetConfig for a context window; never raises."""
    base = budget_for_context_window(context_length)
    try:
        from hermes_cli.config import load_config_readonly, read_raw_config_readonly

        cfg = load_config_readonly() or {}
        raw = read_raw_config_readonly() or {}
    except Exception:  # health: allow BLE001 -- unreadable config falls back to window-scaled defaults
        return base
    if not isinstance(cfg, dict):
        return base

    _explicit, _value, merged_tool_out, raw_tool_out = _resolve_field_sources(cfg, raw)
    legacy_max_bytes = _legacy_max_bytes_override(merged_tool_out, raw_tool_out)
    window_result_pct = _pct(_value("window_result_pct"), DEFAULT_WINDOW_RESULT_PCT)
    window_turn_pct = _pct(_value("window_turn_pct"), DEFAULT_WINDOW_TURN_PCT)
    has_window = isinstance(context_length, int) and context_length > 0

    result_tokens = base.result_tokens
    if _explicit("result_tokens"):
        result_tokens = _positive_or_zero_int(_value("result_tokens"), DEFAULT_RESULT_TOKENS)
    elif legacy_max_bytes is not None:
        result_tokens = max(1, (legacy_max_bytes + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)
    elif has_window and _explicit("window_result_pct"):
        result_tokens = max(_MIN_RESULT_TOKENS, min(int(context_length * window_result_pct), DEFAULT_RESULT_TOKENS))

    turn_tokens = base.turn_tokens
    if _explicit("turn_tokens"):
        turn_tokens = _positive_or_zero_int(_value("turn_tokens"), DEFAULT_TURN_TOKENS)
    elif has_window and _explicit("window_turn_pct"):
        turn_tokens = max(_MIN_TURN_TOKENS, min(int(context_length * window_turn_pct), DEFAULT_TURN_TOKENS))

    preview_head = (
        max(0, _positive_or_zero_int(_value("preview_head_tokens"), DEFAULT_PREVIEW_HEAD_TOKENS))
        if _explicit("preview_head_tokens")
        else base.preview_head_tokens
    )
    preview_tail = (
        max(0, _positive_or_zero_int(_value("preview_tail_tokens"), DEFAULT_PREVIEW_TAIL_TOKENS))
        if _explicit("preview_tail_tokens")
        else base.preview_tail_tokens
    )
    mcp_tokens = base.mcp_result_tokens
    mcp_explicit = base.mcp_explicit
    if _explicit("mcp_result_tokens"):
        mcp_tokens = _positive_or_zero_int(_value("mcp_result_tokens"), DEFAULT_MCP_RESULT_TOKENS)
        mcp_explicit = True
    elif not mcp_explicit and result_tokens > 0:
        mcp_tokens = min(mcp_tokens, result_tokens)
    capture_bytes = (
        max(1, _positive_or_zero_int(_value("capture_bytes"), DEFAULT_CAPTURE_BYTES))
        if _explicit("capture_bytes")
        else base.capture_bytes
    )
    per_tool = _parse_per_tool(_value("per_tool")) if _explicit("per_tool") else dict(base.per_tool)

    if (
        result_tokens == base.result_tokens
        and turn_tokens == base.turn_tokens
        and preview_head == base.preview_head_tokens
        and preview_tail == base.preview_tail_tokens
        and mcp_tokens == base.mcp_result_tokens
        and mcp_explicit == base.mcp_explicit
        and capture_bytes == base.capture_bytes
        and per_tool == base.per_tool
        and window_result_pct == base.window_result_pct
        and window_turn_pct == base.window_turn_pct
    ):
        return base
    return replace(
        base,
        result_tokens=result_tokens,
        turn_tokens=turn_tokens,
        preview_head_tokens=preview_head,
        preview_tail_tokens=preview_tail,
        mcp_result_tokens=mcp_tokens,
        capture_bytes=capture_bytes,
        window_result_pct=window_result_pct,
        window_turn_pct=window_turn_pct,
        per_tool=per_tool,
        mcp_explicit=mcp_explicit,
        # Clear legacy char mirrors so replace() derives fresh char values from the token fields.
        default_result_size=-1,
        turn_budget=-1,
        preview_size=-1,
        mcp_result_size=-1,
        tool_overrides={},
    )


def _budget_for_agent(agent) -> BudgetConfig:
    """Tool-result BudgetConfig resolved for *agent*'s context window and config."""
    try:
        ctx = getattr(getattr(agent, "context_compressor", None), "context_length", None)
        return load_token_budget(int(ctx) if ctx else None)
    except Exception:  # health: allow BLE001 -- broken context length falls back to default budget
        return DEFAULT_BUDGET


__all__ = ["_budget_for_agent", "load_token_budget"]
