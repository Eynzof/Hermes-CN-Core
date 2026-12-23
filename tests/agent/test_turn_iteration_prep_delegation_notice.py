"""turn_iteration_prep: a delegated child's soft-budget wrap-up notice rides the newest tool result.

The notice must never be injected into the turn's user row (the reminder-registry channel):
a later request of the same turn re-sends that row, so editing it is a prompt-cache prefix
break between consecutive child requests. Same cache-safe contract as the iteration warning.
"""

from __future__ import annotations

from types import SimpleNamespace

from agent.context_compressor import _DB_PERSISTED_MARKER
from agent.turn_iteration_prep import _maybe_inject_delegation_budget_notice


def _agent(**kw):
    budget = SimpleNamespace(used=kw.pop("used", 0), max_total=kw.pop("max_total", 120))
    base = dict(
        iteration_budget=budget,
        _delegation_soft_request_budget=1,
        _delegation_hard_request_budget=2,
        _delegation_budget_notice_sent=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_turn_iteration_prep_delegation_budget_notice_appends_once_to_tool_tail():
    agent = _agent(used=1)
    messages = [{"role": "user", "content": "task"}, {"role": "tool", "content": "child-ok"}]
    assert _maybe_inject_delegation_budget_notice(agent, messages) is True
    tail = messages[-1]["content"]
    assert tail.startswith("child-ok")
    assert "Delegation request budget: 1 of 2 model requests used (1 remaining)" in tail
    # The turn's user row is untouched (prefix-safe).
    assert messages[0]["content"] == "task"
    assert agent._delegation_budget_notice_sent is True
    # One shot: the latch refuses a second injection.
    assert _maybe_inject_delegation_budget_notice(agent, messages) is False


def test_turn_iteration_prep_delegation_budget_notice_waits_for_soft_budget():
    agent = _agent(used=0)
    messages = [{"role": "tool", "content": "step-1"}]
    assert _maybe_inject_delegation_budget_notice(agent, messages) is False
    assert messages[-1]["content"] == "step-1"


def test_turn_iteration_prep_delegation_budget_notice_handles_block_content():
    agent = _agent(used=1)
    messages = [{"role": "tool", "content": [{"type": "text", "text": "part"}]}]
    assert _maybe_inject_delegation_budget_notice(agent, messages) is True
    blocks = messages[-1]["content"]
    assert blocks[0] == {"type": "text", "text": "part"}
    assert "Delegation request budget" in blocks[-1]["text"]


def test_turn_iteration_prep_delegation_budget_notice_refuses_persisted_or_non_tool_rows():
    agent = _agent(used=1)
    persisted = [{"role": "tool", "content": "old", _DB_PERSISTED_MARKER: True}]
    assert _maybe_inject_delegation_budget_notice(agent, persisted) is False
    assert persisted[0]["content"] == "old"

    agent = _agent(used=1)
    messages = [{"role": "assistant", "content": "no tool tail"}]
    assert _maybe_inject_delegation_budget_notice(agent, messages) is False

    agent = _agent(used=1, _delegation_soft_request_budget=0)
    messages = [{"role": "tool", "content": "x"}]
    assert _maybe_inject_delegation_budget_notice(agent, messages) is False
