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
    DEFAULT_CAPTURE_BYTES,
    DEFAULT_MCP_RESULT_TOKENS,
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
    window_result_cap,
    window_turn_cap,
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
        "per_tool": {},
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


def _raw_sections(raw: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], set[str], set[str]]:
    if not isinstance(raw, dict):
        return {}, {}, {}, set(), set()
    tb = raw.get("token_budget") if isinstance(raw.get("token_budget"), dict) else {}
    tool_b = raw.get("tool_budget") if isinstance(raw.get("tool_budget"), dict) else {}
    tool_out = raw.get("tool_output") if isinstance(raw.get("tool_output"), dict) else {}
    return tb, tool_b, tool_out, set(tb), set(tool_b)


def load_token_budget(context_length: int | None) -> BudgetConfig:
    """Resolve the effective BudgetConfig for a context window; never raises."""
    base = budget_for_context_window(context_length)
    try:
        from hermes_cli.config import load_config_readonly, read_raw_config_readonly
        cfg = load_config_readonly() or {}
        raw = read_raw_config_readonly() or {}
    except Exception:  # health: allow BLE001 -- an unreadable config falls back to the window-scaled defaults
        return base
    if not isinstance(cfg, dict):
        return base
    merged_tb = cfg.get("token_budget") if isinstance(cfg.get("token_budget"), dict) else {}
    merged_tool_b = cfg.get("tool_budget") if isinstance(cfg.get("tool_budget"), dict) else {}
    merged_tool_out = cfg.get("tool_output") if isinstance(cfg.get("tool_output"), dict) else {}
    _raw_tb, _raw_tool_b, raw_tool_out, raw_tb_keys, raw_tool_b_keys = _raw_sections(raw)
    defaults = _defaults()

    def _explicit(key: str) -> bool:
        if key in raw_tb_keys or key in raw_tool_b_keys:
            return True
        merged_val = merged_tb.get(key, merged_tool_b.get(key))
        return key in (set(merged_tb) | set(merged_tool_b)) and merged_val != defaults.get(key)

    def _value(key: str) -> Any:
        if key in merged_tb:
            return merged_tb[key]
        if key in merged_tool_b:
            return merged_tool_b[key]
        return defaults.get(key)

    explicit_result = _explicit("result_tokens")
    explicit_turn = _explicit("turn_tokens")
    explicit_mcp = _explicit("mcp_result_tokens")
    explicit_pct_result = _explicit("window_result_pct")
    explicit_pct_turn = _explicit("window_turn_pct")
    raw_tool_out_keys = set(raw_tool_out)
    try:
        from hermes_cli.config_defaults import DEFAULT_CONFIG
        default_max_bytes = (DEFAULT_CONFIG.get("tool_output") or {}).get("max_bytes")
    except Exception:  # health: allow BLE001 -- the defaults module is optional; the legacy max_bytes stays unset
        default_max_bytes = None
    legacy_max_bytes = None
    if "max_bytes" in raw_tool_out_keys or (
        "max_bytes" in merged_tool_out
        and merged_tool_out.get("max_bytes") != default_max_bytes
    ):
        try:
            candidate = int(raw_tool_out.get("max_bytes", merged_tool_out.get("max_bytes")))
            if candidate > 0:
                legacy_max_bytes = candidate
        except (TypeError, ValueError):
            legacy_max_bytes = None

    window_result_pct = _pct(_value("window_result_pct"), DEFAULT_WINDOW_RESULT_PCT)
    window_turn_pct = _pct(_value("window_turn_pct"), DEFAULT_WINDOW_TURN_PCT)

    result_tokens = base.result_tokens
    turn_tokens = base.turn_tokens
    has_window = isinstance(context_length, int) and context_length > 0
    if explicit_result:
        result_tokens = _positive_or_zero_int(_value("result_tokens"), DEFAULT_RESULT_TOKENS)
    elif legacy_max_bytes is not None:
        result_tokens = max(1, (legacy_max_bytes + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)
    elif has_window and explicit_pct_result:
        result_tokens = max(_MIN_RESULT_TOKENS, min(
            int(context_length * window_result_pct), window_result_cap(context_length)))
    if explicit_turn:
        turn_tokens = _positive_or_zero_int(_value("turn_tokens"), DEFAULT_TURN_TOKENS)
    elif has_window and explicit_pct_turn:
        turn_tokens = max(_MIN_TURN_TOKENS, min(
            int(context_length * window_turn_pct), window_turn_cap(context_length)))

    preview_head = (max(0, _positive_or_zero_int(_value("preview_head_tokens"), DEFAULT_PREVIEW_HEAD_TOKENS))
                    if _explicit("preview_head_tokens") else base.preview_head_tokens)
    preview_tail = (max(0, _positive_or_zero_int(_value("preview_tail_tokens"), DEFAULT_PREVIEW_TAIL_TOKENS))
                    if _explicit("preview_tail_tokens") else base.preview_tail_tokens)
    mcp_tokens = base.mcp_result_tokens
    mcp_explicit = base.mcp_explicit
    if explicit_mcp:
        mcp_tokens = _positive_or_zero_int(_value("mcp_result_tokens"), DEFAULT_MCP_RESULT_TOKENS)
        mcp_explicit = True
    elif not mcp_explicit and result_tokens > 0:
        mcp_tokens = min(mcp_tokens, result_tokens)
    capture_bytes = (max(1, _positive_or_zero_int(_value("capture_bytes"), DEFAULT_CAPTURE_BYTES))
                     if _explicit("capture_bytes") else base.capture_bytes)
    per_tool: dict[str, int] = {}
    if _explicit("per_tool"):
        raw_per_tool = _value("per_tool")
        if isinstance(raw_per_tool, dict):
            for name, value in raw_per_tool.items():
                try:
                    per_tool[str(name)] = int(value)
                except (TypeError, ValueError):
                    continue
    if (result_tokens == base.result_tokens and turn_tokens == base.turn_tokens
            and preview_head == base.preview_head_tokens and preview_tail == base.preview_tail_tokens
            and mcp_tokens == base.mcp_result_tokens and mcp_explicit == base.mcp_explicit
            and capture_bytes == base.capture_bytes and not per_tool
            and window_result_pct == base.window_result_pct and window_turn_pct == base.window_turn_pct):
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
        # do not pass legacy char fields so replace keeps token-derived mirrors consistent
        default_result_size=None,
        turn_budget=None,
        preview_size=None,
        mcp_result_size=None,
        tool_overrides={},
    )
