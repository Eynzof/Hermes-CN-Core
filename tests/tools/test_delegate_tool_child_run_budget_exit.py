"""delegate_tool_child_run: a child stopped by its request/token budget reports ``budget_exhausted``."""

from __future__ import annotations

from types import SimpleNamespace

from tools.delegate_tool_child_run import _SchemaOutcome, _build_result_entry

_NO_SCHEMA = _SchemaOutcome(schema=None, valid=None, errors=[], retries=0)


def _child(**kw):
    base = dict(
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
    base.update(kw)
    return SimpleNamespace(**base)


def test_delegate_tool_child_run_budget_exhausted_exit_is_reported():
    result = {
        "final_response": "partial findings",
        "completed": False,
        "turn_exit_reason": "budget_exhausted",
        "api_calls": 2,
        "messages": [],
    }
    entry = _build_result_entry(_child(), result, 0, 1.5, _NO_SCHEMA)
    assert entry["exit_reason"] == "budget_exhausted"
    assert entry["truncated"] is True
    assert entry["status"] == "completed"  # a usable partial summary is not a failure
    assert entry["summary"] == "partial findings"
    assert entry["api_calls"] == 2
    assert entry["tokens"] == {"input": 10, "output": 5}


def test_delegate_tool_child_run_budget_exit_without_summary_is_failed():
    result = {
        "final_response": "",
        "completed": False,
        "turn_exit_reason": "budget_exhausted",
        "api_calls": 2,
        "messages": [],
        "error": "no reply",
    }
    entry = _build_result_entry(_child(), result, 0, 1.5, _NO_SCHEMA)
    assert entry["exit_reason"] == "budget_exhausted"
    assert entry["status"] == "failed"
    assert entry["truncated"] is True


def test_delegate_tool_child_run_uncapped_max_iterations_exit_is_unchanged():
    result = {
        "final_response": "partial",
        "completed": False,
        "turn_exit_reason": "max_iterations_reached(2/2)",
        "api_calls": 2,
        "messages": [],
    }
    entry = _build_result_entry(
        _child(_delegation_request_budget_enforced=False), result, 0, 1.5, _NO_SCHEMA)
    assert entry["exit_reason"] == "max_iterations"
    assert entry["truncated"] is True
