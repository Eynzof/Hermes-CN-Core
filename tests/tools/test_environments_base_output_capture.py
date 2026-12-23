"""environments.base_output: the foreground collector's capture ceiling follows the active budget."""

from __future__ import annotations

from types import SimpleNamespace

from tools.budget_config import BudgetConfig
from tools.environments.base_output import _new_output_collector
from tools.tool_output_bound import executor_bounds_scope


def test_environments_base_output_capture_uses_token_budget_bytes_in_executor_scope(monkeypatch):
    monkeypatch.setattr("agent.token_budget.load_token_budget", lambda ctx: BudgetConfig(capture_bytes=123456))
    with executor_bounds_scope():
        collector = _new_output_collector(SimpleNamespace(), True)
    assert collector.max_chars == 123456


def test_environments_base_output_capture_uses_tool_output_max_bytes_outside_scope(monkeypatch):
    monkeypatch.setattr("tools.tool_output_limits.get_max_bytes", lambda: 4321)
    collector = _new_output_collector(SimpleNamespace(), True)
    assert collector.max_chars == 4321


def test_environments_base_output_unbounded_capture_ignores_the_budget(monkeypatch):
    monkeypatch.setattr("agent.token_budget.load_token_budget", lambda ctx: BudgetConfig(capture_bytes=123456))
    with executor_bounds_scope():
        collector = _new_output_collector(SimpleNamespace(), False)
    assert collector.max_chars != 123456
