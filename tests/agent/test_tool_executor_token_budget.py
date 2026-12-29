"""tool_executor: the per-agent budget resolves through the config-aware token budget loader."""

from __future__ import annotations

from types import SimpleNamespace

from tools.budget_config import BudgetConfig, budget_for_context_window


def test_tool_executor_budget_for_agent_reads_token_budget(monkeypatch):
    from agent import tool_executor

    seen = {}
    fake = BudgetConfig(result_tokens=1234, turn_tokens=5678)

    def fake_loader(context_length):
        seen["ctx"] = context_length
        return fake

    monkeypatch.setattr("agent.token_budget.load_token_budget", fake_loader)
    agent = SimpleNamespace(context_compressor=SimpleNamespace(context_length=64000))
    assert tool_executor._budget_for_agent(agent) is fake
    assert seen["ctx"] == 64000


def test_tool_executor_budget_for_agent_falls_back_when_loader_raises(monkeypatch):
    from agent import tool_executor

    def boom(context_length):
        raise RuntimeError("config load failed")

    monkeypatch.setattr("agent.token_budget.load_token_budget", boom)
    agent = SimpleNamespace(context_compressor=SimpleNamespace(context_length=64000))
    assert tool_executor._budget_for_agent(agent) == budget_for_context_window(64000)
