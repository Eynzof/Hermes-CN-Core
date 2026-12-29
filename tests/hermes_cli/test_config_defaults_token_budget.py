"""DEFAULT_CONFIG carries the token-efficiency defaults (budget, surface governor, compaction gate).

A config-load failure falls back to DEFAULT_CONFIG, so these values are what every
profile gets out of the box: the shipped defaults are the contract.
"""

from __future__ import annotations

from hermes_cli.config_defaults import DEFAULT_CONFIG


def test_config_defaults_token_budget_section():
    tb = DEFAULT_CONFIG["token_budget"]
    assert tb["result_tokens"] == 2_000
    assert tb["turn_tokens"] == 8_000
    assert tb["preview_head_tokens"] == 500
    assert tb["preview_tail_tokens"] == 300
    assert tb["mcp_result_tokens"] == 2_000
    assert tb["capture_bytes"] == 5_000_000
    assert tb["window_result_pct"] == 0.01
    assert tb["window_turn_pct"] == 0.05
    assert tb["per_tool"] == {}


def test_config_defaults_terminal_token_kill_is_opt_in():
    # RTK rewriting is opt-in: the bounded-output envelope is the default mechanism.
    assert DEFAULT_CONFIG["terminal"]["token_kill"] is False


def test_config_defaults_tool_search_surface_governor():
    ts = DEFAULT_CONFIG["tools"]["tool_search"]
    assert ts["surface_budget_tokens"] == 10_000
    assert ts["surface_context_ratio"] == 0.10
    # Bundled niche plugin toolsets are deferred by data, not by hard-coded names.
    assert ts["exposure"] == {"moss": "deferred"}
    assert ts["always_load"] == []
    assert ts["hidden"] == []


def test_config_defaults_compression_prepare_ahead_auto_gate():
    compression = DEFAULT_CONFIG["compression"]
    assert compression["prepare_ahead"] == "auto"
    assert compression["min_prepare_turns"] == 2
    assert compression["min_prepare_growth_ratio"] == 0.15


def test_config_defaults_delegation_child_budgets():
    delegation = DEFAULT_CONFIG["delegation"]
    assert delegation["child_soft_request_budget"] == 60
    assert delegation["child_hard_request_budget"] == 120
    assert delegation["child_token_budget"] == 0
    assert delegation["child_budget_notice"] is True


def test_config_defaults_code_execution_dynamic_stubs():
    code = DEFAULT_CONFIG["code_execution"]
    assert code["dynamic_stubs"] is True
    assert "delegate_task" in code["deny_tools"]
    assert "execute_code" in code["deny_tools"]
    assert "browser_*" in code["deny_tools"]
