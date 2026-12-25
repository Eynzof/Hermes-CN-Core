"""Delegation child budgets & FIFO admission queue (P-079 / P-083)."""
from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import pytest

from agent import turn_finalizer as tf
from agent import turn_iteration_prep as tip
from agent.subagents import background as bg
from agent.subagents import child_run as cr
from agent.subagents import config as cfg_mod
from tests.waiting import wait_until


def test_child_budget_defaults_and_clamping():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    deleg = DEFAULT_CONFIG["delegation"]
    assert deleg["child_soft_request_budget"] == 60
    assert deleg["child_hard_request_budget"] == 120
    assert deleg["child_token_budget"] == 0
    assert deleg["child_budget_notice"] is True
    assert deleg["max_queued_children"] == 20
    assert deleg["release_slot_on_human_wait"] is True
    assert deleg["max_pending_human_escalations"] == 5

    budget = SimpleNamespace(max_total=250, used=0)
    agent = SimpleNamespace(max_iterations=250, iteration_budget=budget)
    cfg_mod.attach_child_budget(agent)
    assert agent._delegation_request_budget_enforced is True
    assert agent._delegation_hard_request_budget == 120
    assert agent._delegation_soft_request_budget == 60
    assert agent.max_iterations == 120
    assert budget.max_total == 120
    assert getattr(agent, "_delegation_token_budget", 0) == 0


def test_hard_budget_must_exceed_soft_and_respects_finite_max_iterations(monkeypatch):
    monkeypatch.setattr(
        cfg_mod,
        "_load_config",
        lambda: {"child_soft_request_budget": 10, "child_hard_request_budget": 3},
    )
    assert cfg_mod._get_child_hard_request_budget() == 11

    monkeypatch.setattr(
        cfg_mod,
        "_load_config",
        lambda: {"max_iterations": 5, "child_soft_request_budget": 2, "child_hard_request_budget": 40},
    )
    assert cfg_mod._get_child_soft_request_budget() == 2
    assert cfg_mod._get_child_hard_request_budget() == 5


def test_soft_budget_notice_appends_once_to_newest_tool_result_cache_safely():
    agent = SimpleNamespace(
        _delegation_soft_request_budget=3,
        _delegation_hard_request_budget=6,
        _delegation_budget_notice_sent=False,
        iteration_budget=SimpleNamespace(used=3),
    )
    messages = [
        {"role": "user", "content": "goal"},
        {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'},
    ]
    assert tip._maybe_inject_delegation_budget_notice(agent, messages) is True
    assert "Delegation request budget: 3 of 6" in messages[-1]["content"]
    assert "Wrap up now" in messages[-1]["content"]
    assert agent._delegation_budget_notice_sent is True
    # One-shot: does not inject again.
    assert tip._maybe_inject_delegation_budget_notice(agent, messages) is False


def test_turn_finalizer_and_child_run_report_budget_exhausted_cleanly():
    budget = SimpleNamespace(remaining=0, used=2, max_total=2)
    agent = SimpleNamespace(
        max_iterations=2,
        iteration_budget=budget,
        quiet_mode=True,
        _delegation_request_budget_enforced=True,
        _delegation_hard_request_budget=2,
        _delegation_budget_exhausted=False,
    )
    messages = [
        {"role": "user", "content": "child task"},
        {"role": "assistant", "content": "partial findings so far"},
    ]
    final_response, exit_reason, preserved, interrupted = tf._resolve_budget_fallback(
        agent,
        final_response=None,
        api_call_count=2,
        interrupted=False,
        failed=False,
        messages=messages,
        _turn_exit_reason="unknown",
        _pending_verification_response=None,
        _pending_verification_response_previewed=False,
        logger=logging.getLogger("test"),
    )
    assert exit_reason == "budget_exhausted"
    assert final_response == "partial findings so far"
    assert preserved is False and interrupted is False

    child = SimpleNamespace(
        model="m",
        session_prompt_tokens=10,
        session_completion_tokens=5,
        session_estimated_cost_usd=0.0,
        session_cost_status=None,
        _delegate_role="leaf",
        _delegation_request_budget_enforced=True,
        _delegation_hard_request_budget=2,
        _delegation_token_budget=0,
    )
    no_schema = cr._SchemaOutcome(schema=None, valid=None, errors=[], retries=0)
    entry = cr._build_result_entry(
        child,
        {"final_response": "partial findings", "completed": False, "turn_exit_reason": "budget_exhausted", "api_calls": 2, "messages": []},
        0,
        1.2,
        no_schema,
    )
    assert entry["exit_reason"] == "budget_exhausted"
    assert entry["truncated"] is True
    assert entry["status"] == "completed"


@pytest.fixture
def clean_async_registry():
    bg._reset_for_tests()
    yield
    if bg._executor is not None:
        bg._executor.shutdown(wait=True)
    bg._reset_for_tests()


def test_fifo_queue_admits_in_order_and_human_wait_releases_slot(clean_async_registry):
    first_started = threading.Event()
    first_release = threading.Event()
    second_started = threading.Event()
    second_release = threading.Event()
    third_started = threading.Event()
    order: list[str] = []

    def run_first():
        order.append("first")
        first_started.set()
        assert first_release.wait(10)
        return {"status": "completed", "summary": "first done"}

    def run_second():
        order.append("second")
        second_started.set()
        assert second_release.wait(10)
        return {"status": "completed", "summary": "second done"}

    def run_third():
        order.append("third")
        third_started.set()
        return {"status": "completed", "summary": "third done"}

    r1 = bg.dispatch_async_delegation(
        goal="first", context=None, toolsets=None, role="leaf", model="m",
        session_key="s", runner=run_first, max_async_children=1, max_queued_children=5,
    )
    assert r1["status"] == "dispatched" and not r1.get("queued")
    assert first_started.wait(5)

    r2 = bg.dispatch_async_delegation(
        goal="second", context=None, toolsets=None, role="leaf", model="m",
        session_key="s", runner=run_second, max_async_children=1, max_queued_children=5,
    )
    r3 = bg.dispatch_async_delegation(
        goal="third", context=None, toolsets=None, role="leaf", model="m",
        session_key="s", runner=run_third, max_async_children=1, max_queued_children=5,
    )
    assert r2["status"] == "dispatched" and r2.get("queued") is True
    assert r3["status"] == "dispatched" and r3.get("queued") is True
    assert not second_started.is_set() and not third_started.is_set()

    # Marking first as awaiting_human releases its slot -> second starts in FIFO order.
    assert bg.mark_awaiting_human(r1["delegation_id"], reason="need login") is True
    assert second_started.wait(5)
    assert not third_started.is_set()

    # Finishing second releases its slot -> third starts next.
    second_release.set()
    assert third_started.wait(5)
    first_release.set()

    wait_until(lambda: bg.active_count() == 0, timeout=5.0, what="all queued delegations finish")
    assert order == ["first", "second", "third"]
