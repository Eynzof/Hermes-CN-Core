"""Token-budget policy for tool results (single authority, pure data).

All budgets are expressed in tokens (chars/4, the repo-wide ``CHARS_PER_TOKEN``
convention). ``BudgetConfig.resolve_threshold`` keeps returning characters for
older callers; new code uses ``resolve_token_budget`` and the token fields.

Per-tool resolution: pinned > per_tool (tokens) > legacy tool_overrides (chars) >
mcp_ prefix > registry > default.

Desktop-calibrated defaults:
- ``result_tokens = 12_000`` (~48 KB) and ``turn_tokens = 48_000`` (~192 KB) keep
  interactive desktop/CLI workflows productive without truncation-induced re-read
  loops, while explicit ``token_budget:`` config can tighten arbitrarily (e.g. 2,000 /
  8,000 for constrained runs).
- ``mcp_result_tokens = 8_000`` (~32 KB) keeps un-paginated MCP responses tighter
  than the generic per-result cap.
- ``DEFAULT_PER_TOOL = {"skill_view": 24_000}`` ensures built-in skills are not
  clipped on first load (instructional tools should not force pagination re-reads).
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Same rough estimate as agent.model_metadata.CHARS_PER_TOKEN; kept local so this
# pure-data module stays free of heavy agent.model_metadata / auth imports.
CHARS_PER_TOKEN: int = 4

# Legacy module alias kept for callers/tests referencing the shared estimator.
_CHARS_PER_TOKEN: int = CHARS_PER_TOKEN

# Never overridden; read_file=inf prevents infinite persist->read->persist loops.
PINNED_THRESHOLDS: dict[str, float] = {"read_file": float("inf")}

# Token defaults (chars/4 estimation). 0 for a cap disables that cap.
DEFAULT_RESULT_TOKENS: int = 12_000
DEFAULT_TURN_TOKENS: int = 48_000
DEFAULT_PREVIEW_HEAD_TOKENS: int = 500
DEFAULT_PREVIEW_TAIL_TOKENS: int = 300
DEFAULT_MCP_RESULT_TOKENS: int = 8_000
DEFAULT_CAPTURE_BYTES: int = 5_000_000
DEFAULT_WINDOW_RESULT_PCT: float = 0.06
DEFAULT_WINDOW_TURN_PCT: float = 0.24
DEFAULT_PER_TOOL: dict[str, int] = {"skill_view": 24_000}

_MIN_RESULT_TOKENS: int = 1_000
_MIN_TURN_TOKENS: int = 4_000

# Legacy char mirrors (derived from the token defaults).
DEFAULT_RESULT_SIZE_CHARS: int = DEFAULT_RESULT_TOKENS * CHARS_PER_TOKEN
DEFAULT_TURN_BUDGET_CHARS: int = DEFAULT_TURN_TOKENS * CHARS_PER_TOKEN
DEFAULT_PREVIEW_SIZE_CHARS: int = DEFAULT_PREVIEW_HEAD_TOKENS * CHARS_PER_TOKEN
DEFAULT_MCP_RESULT_SIZE_CHARS: int = DEFAULT_MCP_RESULT_TOKENS * CHARS_PER_TOKEN
MCP_TOOL_PREFIX: str = "mcp_"

# Legacy window fractions and floors.
_PER_RESULT_WINDOW_FRACTION: float = DEFAULT_WINDOW_RESULT_PCT
_PER_TURN_WINDOW_FRACTION: float = DEFAULT_WINDOW_TURN_PCT
_MIN_RESULT_SIZE_CHARS: int = _MIN_RESULT_TOKENS * CHARS_PER_TOKEN
_MIN_TURN_BUDGET_CHARS: int = _MIN_TURN_TOKENS * CHARS_PER_TOKEN


def _configured_mcp_result_size() -> int:
    """Legacy ``tool_budget.mcp_result_size_chars`` (chars), default when unset."""
    raw = _configured_mcp_result_size_raw()
    return raw if raw is not None else DEFAULT_MCP_RESULT_SIZE_CHARS


def _configured_mcp_result_size_raw() -> int | None:
    """Explicit positive legacy ``tool_budget.mcp_result_size_chars`` or None."""
    try:
        from hermes_cli.config import load_config_readonly  # health: allow PLC0415 -- pure-data module defers config import until queried

        data = load_config_readonly()
        block = data.get("tool_budget") if isinstance(data, dict) else None
        raw = block.get("mcp_result_size_chars") if isinstance(block, dict) else None
        if raw is not None and int(raw) > 0:
            return int(raw)
    except Exception:  # health: allow BLE001, S110 -- unreadable config means no legacy MCP override
        pass
    return None


def _cap_zero_as_inf(value: float) -> float:
    """0 (or a non-positive value) disables a cap: treat as pinned/uncapped."""
    if value == float("inf"):
        return float("inf")
    try:
        return float("inf") if float(value) <= 0 else value
    except (TypeError, ValueError):
        return float("inf")


@dataclass(frozen=True)
class BudgetConfig:
    """Immutable resolved token budgets for one turn/session.

    Token fields are authoritative. Legacy char constructor arguments
    (``default_result_size``, ``turn_budget``, ``preview_size``, ``mcp_result_size``,
    ``tool_overrides``) are still accepted so existing callers/tests keep working.
    """

    result_tokens: int = DEFAULT_RESULT_TOKENS
    turn_tokens: int = DEFAULT_TURN_TOKENS
    preview_head_tokens: int = DEFAULT_PREVIEW_HEAD_TOKENS
    preview_tail_tokens: int = DEFAULT_PREVIEW_TAIL_TOKENS
    mcp_result_tokens: int = DEFAULT_MCP_RESULT_TOKENS
    capture_bytes: int = DEFAULT_CAPTURE_BYTES
    window_result_pct: float = DEFAULT_WINDOW_RESULT_PCT
    window_turn_pct: float = DEFAULT_WINDOW_TURN_PCT
    per_tool: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_PER_TOOL))
    # Legacy char knobs (-1 = derive from the token fields in __post_init__).
    default_result_size: int = -1
    turn_budget: int = -1
    preview_size: int = -1
    mcp_result_size: int = -1
    tool_overrides: dict[str, int] = field(default_factory=dict)
    # True when the MCP budget came from an explicit legacy/token override (not capped
    # by the window-scaled result budget).
    mcp_explicit: bool = False

    def __post_init__(self) -> None:
        if self.default_result_size >= 0:
            object.__setattr__(self, "result_tokens", max(1, int(self.default_result_size) // CHARS_PER_TOKEN or 1))
        else:
            object.__setattr__(self, "default_result_size", int(self.result_tokens) * CHARS_PER_TOKEN)
        if self.turn_budget >= 0:
            object.__setattr__(self, "turn_tokens", max(1, int(self.turn_budget) // CHARS_PER_TOKEN or 1))
        else:
            object.__setattr__(self, "turn_budget", int(self.turn_tokens) * CHARS_PER_TOKEN)
        if self.preview_size >= 0:
            object.__setattr__(self, "preview_head_tokens", max(1, int(self.preview_size) // CHARS_PER_TOKEN or 1))
            # Legacy ``preview_size`` was a head-only window: zero out tail so callers
            # passing a small char preview don't widen the envelope past the body.
            object.__setattr__(self, "preview_tail_tokens", 0)
        else:
            object.__setattr__(self, "preview_size", int(self.preview_head_tokens) * CHARS_PER_TOKEN)
        if self.mcp_result_size >= 0:
            object.__setattr__(self, "mcp_result_tokens", max(1, int(self.mcp_result_size) // CHARS_PER_TOKEN or 1))
        else:
            object.__setattr__(self, "mcp_result_size", int(self.mcp_result_tokens) * CHARS_PER_TOKEN)

    def resolve_token_budget(self, tool_name: str) -> int | float:
        """Per-tool result budget in TOKENS (``inf`` for pinned/uncapped tools)."""
        if tool_name in PINNED_THRESHOLDS:
            v = PINNED_THRESHOLDS[tool_name]
            return float("inf") if v == float("inf") else max(1, int(v) // CHARS_PER_TOKEN or 1)
        if tool_name in self.per_tool:
            return _cap_zero_as_inf(self.per_tool[tool_name])
        if tool_name in self.tool_overrides:
            v = self.tool_overrides[tool_name]
            if v == float("inf"):
                return float("inf")
            return float(_cap_zero_as_inf(v)) if float(v) <= 0 else max(1, int(v) // CHARS_PER_TOKEN or 1)
        if tool_name.startswith(MCP_TOOL_PREFIX):
            tok = self.mcp_result_tokens
            if not self.mcp_explicit and self.result_tokens > 0:
                tok = min(tok, self.result_tokens)
            return _cap_zero_as_inf(tok)
        if self.result_tokens <= 0:
            return float("inf")
        from tools.registry import registry  # health: allow PLC0415 -- breaks tools.registry <-> tools.results <-> tools.budget_config cycle

        registry_value = registry.get_max_result_size(tool_name, default=self.default_result_size)
        if registry_value == float("inf"):
            return float("inf")
        reg_tokens = max(1, int(registry_value) // CHARS_PER_TOKEN or 1)
        return min(reg_tokens, self.result_tokens)

    def resolve_threshold(self, tool_name: str) -> int | float:
        """Per-tool result budget in CHARACTERS (legacy callers; ``inf`` preserved)."""
        if tool_name in PINNED_THRESHOLDS:
            v = PINNED_THRESHOLDS[tool_name]
            return float("inf") if v == float("inf") else int(v)
        if tool_name in self.tool_overrides:
            return self.tool_overrides[tool_name]
        if tool_name.startswith(MCP_TOOL_PREFIX) and self.mcp_explicit and self.mcp_result_size is not None:
            return int(self.mcp_result_size)
        tok = self.resolve_token_budget(tool_name)
        if tok == float("inf"):
            return float("inf")
        return int(tok) * CHARS_PER_TOKEN


DEFAULT_BUDGET = BudgetConfig()


def _scaled_budget(context_length: int | None) -> BudgetConfig:
    """Pure window-scaled token budget (clamped to defaults as a CAP; floors kept)."""
    if not context_length or context_length <= 0:
        return DEFAULT_BUDGET
    result_tokens = max(_MIN_RESULT_TOKENS, min(int(context_length * DEFAULT_WINDOW_RESULT_PCT), DEFAULT_RESULT_TOKENS))
    turn_tokens = max(_MIN_TURN_TOKENS, min(int(context_length * DEFAULT_WINDOW_TURN_PCT), DEFAULT_TURN_TOKENS))
    mcp_tokens = min(DEFAULT_MCP_RESULT_TOKENS, result_tokens)
    return BudgetConfig(
        result_tokens=result_tokens,
        turn_tokens=turn_tokens,
        mcp_result_tokens=mcp_tokens,
        preview_head_tokens=DEFAULT_PREVIEW_HEAD_TOKENS,
        preview_tail_tokens=DEFAULT_PREVIEW_TAIL_TOKENS,
        capture_bytes=DEFAULT_CAPTURE_BYTES,
        window_result_pct=DEFAULT_WINDOW_RESULT_PCT,
        window_turn_pct=DEFAULT_WINDOW_TURN_PCT,
    )


def budget_for_context_window(context_length: int | None) -> BudgetConfig:
    """Budget scaled to the model's context window (legacy MCP config still honoured here)."""
    base = _scaled_budget(context_length)
    raw_mcp = _configured_mcp_result_size_raw()
    if raw_mcp is None:
        return base
    tokens = max(1, (raw_mcp + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)
    return BudgetConfig(
        result_tokens=base.result_tokens,
        turn_tokens=base.turn_tokens,
        preview_head_tokens=base.preview_head_tokens,
        preview_tail_tokens=base.preview_tail_tokens,
        mcp_result_tokens=tokens,
        capture_bytes=base.capture_bytes,
        window_result_pct=base.window_result_pct,
        window_turn_pct=base.window_turn_pct,
        mcp_explicit=True,
    )
