"""delegate_tool_config: the child request/token budget knobs installed by ``attach_child_budget``."""

from __future__ import annotations

from types import SimpleNamespace

from tools.delegate_tool_config import (
    _get_child_hard_request_budget,
    _get_child_soft_request_budget,
    attach_child_budget,
    delegation_budget_notice_text,
)


def test_delegate_tool_config_attach_child_budget_clamps_the_durable_iteration_cap():
    budget = SimpleNamespace(max_total=250, used=0)
    agent = SimpleNamespace(max_iterations=250, iteration_budget=budget)

    attach_child_budget(agent)

    # Defaults: soft 60 / hard 120, both below the 250-iteration default.
    assert agent._delegation_request_budget_enforced is True
    assert agent._delegation_hard_request_budget == 120
    assert agent._delegation_soft_request_budget == 60
    assert agent.max_iterations == 120  # durable: turn_context rebuilds iteration_budget from it
    assert budget.max_total == 120
    assert getattr(agent, "_delegation_token_budget", 0) == 0


def test_delegate_tool_config_hard_budget_never_exceeds_delegation_max_iterations(monkeypatch):
    from hermes_cli.config import atomic_config_write, get_config_path

    atomic_config_write(get_config_path(), {
        "delegation": {"max_iterations": 5, "child_soft_request_budget": 2, "child_hard_request_budget": 40},
    })
    assert _get_child_soft_request_budget() == 2
    assert _get_child_hard_request_budget() == 5


def test_delegate_tool_config_hard_budget_must_exceed_soft_budget():
    from hermes_cli.config import atomic_config_write, get_config_path

    atomic_config_write(get_config_path(), {
        "delegation": {"child_soft_request_budget": 10, "child_hard_request_budget": 3},
    })
    assert _get_child_hard_request_budget() == 11


def test_delegate_tool_config_budget_notice_text():
    text = delegation_budget_notice_text(60, 120)
    assert "Delegation request budget: 60 of 120 model requests used (60 remaining)" in text
    assert "Wrap up now" in text
    assert "unlimited" in delegation_budget_notice_text(1, 0)
