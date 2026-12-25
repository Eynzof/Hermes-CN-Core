"""Behavior contracts for tool-surface exposure control, surface budget,
reachable_tool_names capability gates, and E3 desktop core-direct invariants (P-171)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def _td(name: str, desc_len: int = 200) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Tool {name}. " + ("x" * desc_len),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


def test_e3_default_policy_keeps_high_frequency_core_tools_direct_even_on_small_context():
    """E3 red line: web_search, memory, skill_view, terminal and file tools must remain direct by default."""
    from tools.deferral import ToolSearchConfig, assemble_tool_defs

    cfg = ToolSearchConfig.from_raw({})
    core_direct = ["terminal", "read_file", "write_file", "patch", "search_files", "web_search", "memory", "skill_view"]
    defs = [_td(n, desc_len=1200) for n in core_direct] + [_td("manage_connections", desc_len=800)]
    # Even on a small 32K context window, default policy must never hide E3 core tools.
    res = assemble_tool_defs(defs, context_length=32_000, config=cfg)
    visible_names = {t["function"]["name"] for t in res.tool_defs}
    for name in core_direct:
        assert name in visible_names, f"E3 violation: {name} was deferred under default config"
    assert "manage_connections" not in visible_names
    assert "tool_search" in visible_names


def test_exposure_always_load_and_hidden_controls():
    from tools.deferral import (
        ToolSearchConfig,
        assemble_tool_defs,
        classify_tool_name,
        is_hidden_tool_name,
    )

    cfg = ToolSearchConfig.from_raw({
        "enabled": "on",
        "exposure": {
            "web_search": "deferred",
            "moss_search": "codemode",
            "secret_tool": "hidden",
            "manage_connections": "direct",
        },
        "always_load": ["todo_list"],
        "hidden": ["cronjob_manage"],
    })
    assert classify_tool_name("web_search", cfg) == "second_class"
    assert classify_tool_name("moss_search", cfg) == "second_class"
    assert classify_tool_name("secret_tool", cfg) == "hidden"
    assert classify_tool_name("cronjob_manage", cfg) == "hidden"
    assert classify_tool_name("manage_connections", cfg) == "first_class"
    assert classify_tool_name("todo_list", cfg) == "first_class"
    assert is_hidden_tool_name("secret_tool", cfg) is True
    assert is_hidden_tool_name("cronjob_manage", cfg) is True

    defs = [
        _td("terminal"),
        _td("web_search"),
        _td("moss_search"),
        _td("secret_tool"),
        _td("cronjob_manage"),
        _td("manage_connections"),
        _td("todo_list"),
    ]
    res = assemble_tool_defs(defs, context_length=128_000, config=cfg)
    visible_names = {t["function"]["name"] for t in res.tool_defs}
    assert {"terminal", "manage_connections", "todo_list", "tool_search"} <= visible_names
    assert "web_search" not in visible_names
    assert "moss_search" not in visible_names
    assert "secret_tool" not in visible_names
    assert "cronjob_manage" not in visible_names
    assert res.hidden_count == 2
    assert "web_search" in res.deferred_names
    assert "moss_search" in res.deferred_names


def test_surface_budget_demotes_non_whitelisted_visible_tools():
    from tools.deferral import ToolSearchConfig, assemble_tool_defs, effective_surface_budget

    cfg = ToolSearchConfig.from_raw({
        "enabled": "auto",
        "surface_budget_tokens": 300,
        "surface_context_ratio": 0.10,
        "always_load": ["extra_pinned"],
    })
    assert effective_surface_budget(cfg, 100_000) == 300
    assert effective_surface_budget(cfg, 1_000) == 100

    defs = [
        _td("extra_pinned", desc_len=400),
        _td("extra_a", desc_len=800),
        _td("extra_b", desc_len=800),
        _td("extra_c", desc_len=800),
    ]
    res = assemble_tool_defs(defs, context_length=100_000, config=cfg)
    assert res.activated is True
    visible = {t["function"]["name"] for t in res.tool_defs}
    assert "extra_pinned" in visible
    assert "tool_search" in visible
    assert res.deferred_count >= 1


def test_reachable_tool_names_includes_deferred_tools_for_capability_gates():
    from agent.system_prompt import _tool_guidance_block
    from agent.tool_search_activation import reachable_tool_names

    agent = SimpleNamespace(
        valid_tool_names={"terminal", "tool_search", "tool_describe", "tool_call"},
        deferred_tool_names=frozenset({"session_search", "skill_manage", "memory"}),
        _memory_enabled=True,
        _user_profile_enabled=True,
        _kanban_worker_guidance="",
    )
    reachable = reachable_tool_names(agent)
    assert {"terminal", "session_search", "skill_manage", "memory"} <= reachable
    guidance = _tool_guidance_block(agent)
    assert guidance is not None
    assert "session_search" in guidance
    assert "skill_manage" in guidance


def test_direct_call_gate_refuses_hidden_tool_at_dispatch(monkeypatch):
    from tools.calls import handle_function_call
    from tools.deferral import ToolSearchConfig
    from tools.registry import registry

    hidden_cfg = ToolSearchConfig.from_raw({"hidden": ["web_search"]})
    monkeypatch.setattr("tools.deferral.load_config_readonly", lambda: hidden_cfg)
    dispatched: list[str] = []
    monkeypatch.setattr(registry, "dispatch", lambda name, *a, **kw: dispatched.append(name) or "{}")

    raw = handle_function_call("web_search", {"query": "test"})
    payload = json.loads(raw)
    assert "hidden" in payload.get("error", "").lower()
    assert dispatched == []
