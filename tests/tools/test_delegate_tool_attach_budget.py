"""delegate_tool: ``_build_child_agent`` installs the child request/token budgets on the child."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

from agent.iteration_budget import IterationBudget


def _mock_parent() -> MagicMock:
    parent = MagicMock()
    parent.base_url = "https://openrouter.ai/api/v1"
    parent.api_key = "k"
    parent.provider = "openrouter"
    parent.api_mode = "chat_completions"
    parent.model = "anthropic/claude-sonnet-4"
    parent.platform = "cli"
    parent.providers_allowed = None
    parent.providers_ignored = None
    parent.providers_order = None
    parent.provider_sort = None
    parent._session_db = None
    parent._delegate_depth = 0
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = None
    parent.tool_progress_callback = None
    parent.thinking_callback = None
    parent.enabled_toolsets = ["terminal"]
    parent.disabled_toolsets = []
    parent.session_id = "parent-sess"
    return parent


def test_delegate_tool_build_child_agent_installs_the_child_budget():
    from tools.delegate_tool import _build_child_agent

    child = MagicMock()
    child.max_iterations = 250
    child.iteration_budget = IterationBudget(250)

    with patch("run_agent.AIAgent", return_value=child):
        built = _build_child_agent(
            task_index=0, goal="inspect", context=None, toolsets=["terminal"], model=None,
            max_iterations=250, parent_agent=_mock_parent(), task_count=1, role="leaf",
        )

    assert built is child
    assert built._delegation_request_budget_enforced is True
    assert built._delegation_hard_request_budget == 120  # default child_hard_request_budget
    assert built.max_iterations == 120
    assert built.iteration_budget.max_total == 120
