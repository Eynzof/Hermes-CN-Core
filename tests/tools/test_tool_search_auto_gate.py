"""Budget-gated ``tools.tool_search.enabled: "auto"`` (P-077): small toolsets stay eager."""
from __future__ import annotations

from tools.tool_search import ToolSearchConfig, assemble_tool_defs, should_activate


def _tool(name, description="", *, chars=0):
    if chars:
        description = ("x" * chars)
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {}}}}


def _auto_config(**overrides):
    raw = {"enabled": "auto", "defer": [], "first_class": [], **overrides}
    return ToolSearchConfig.from_raw(raw, explicit_keys=set(raw))


def _defer_only_defs(count, *, chars=0):
    names = [f"ext_tool_{i:03d}" for i in range(count)]
    raw = {"enabled": "auto", "defer": names, "first_class": []}
    config = ToolSearchConfig.from_raw(raw, explicit_keys=set(raw))
    return [_tool(n, chars=chars) for n in names], config


def test_64_deferrable_tools_stay_eager():
    defs, config = _defer_only_defs(64)
    result = assemble_tool_defs(defs, context_length=200_000, config=config)
    assert result.activated is False
    assert result.tool_defs == defs
    assert result.tier == 0


def test_65_deferrable_tools_activate_the_bridge():
    defs, config = _defer_only_defs(65)
    result = assemble_tool_defs(defs, context_length=200_000, config=config)
    assert result.activated is True
    assert result.deferred_count == 65
    assert any(t["function"]["name"] == "tool_search" for t in result.tool_defs)


def test_token_leg_uses_min_of_absolute_cap_and_context_ratio():
    config = _auto_config()
    # 100K context: cap = min(27_500, 15_000) = 15_000 tokens.
    assert should_activate(config, 14_999, 100_000, deferrable_count=1) is False
    assert should_activate(config, 15_001, 100_000, deferrable_count=1) is True
    # 400K context: cap = min(27_500, 60_000) = 27_500 tokens.
    assert should_activate(config, 27_000, 400_000, deferrable_count=1) is False
    assert should_activate(config, 27_501, 400_000, deferrable_count=1) is True


def test_token_leg_activates_with_few_tools():
    defs, config = _defer_only_defs(2, chars=40_000)  # ~20K tokens > 15K cap at 100K context
    result = assemble_tool_defs(defs, context_length=100_000, config=config)
    assert result.activated is True


def test_on_always_defers_and_off_never_does():
    on = _auto_config(enabled="on")
    off = _auto_config(enabled="off")
    assert should_activate(on, 1, 200_000, deferrable_count=1) is True
    assert should_activate(off, 100_000, 200_000, deferrable_count=1000) is False
    assert should_activate(off, 0, 200_000, deferrable_count=0, connections_granted=True) is False


def test_connections_granted_activates_with_zero_deferrable_tools():
    config = _auto_config()
    assert should_activate(config, 0, 200_000, deferrable_count=0, connections_granted=True) is True
    result = assemble_tool_defs([_tool("terminal")], context_length=200_000, config=config)
    # no connector tool in scope -> stays eager
    assert result.activated is False


def test_config_parsing_clamps_and_can_disable_the_count_leg():
    default = _auto_config()
    assert default.defer_max_tools == 64
    assert default.defer_max_tokens == 27_500
    assert default.auto_context_ratio == 0.15
    assert default.listing_max_tokens == 2000

    disabled_count = ToolSearchConfig.from_raw(
        {"enabled": "auto", "defer_max_tools": 0}, explicit_keys={"defer_max_tools"})
    assert disabled_count.defer_max_tools == 0
    assert should_activate(disabled_count, 10, 200_000, deferrable_count=500) is False

    clamped = ToolSearchConfig.from_raw(
        {"defer_max_tools": 999_999, "defer_max_tokens": 1, "auto_context_ratio": 99},
        explicit_keys={"defer_max_tools", "defer_max_tokens", "auto_context_ratio"})
    assert clamped.defer_max_tools == 10_000
    assert clamped.defer_max_tokens == 200
    assert clamped.auto_context_ratio == 1.0
    clamped_low = ToolSearchConfig.from_raw(
        {"defer_max_tools": -5, "auto_context_ratio": -1},
        explicit_keys={"defer_max_tools", "auto_context_ratio"})
    assert clamped_low.defer_max_tools == 0
    assert clamped_low.auto_context_ratio == 0.0
