"""turn_finalizer: a delegated child cut off by its request/token budget exits cleanly.

The child loop stops on ``budget_exhausted``; the finalizer must keep that exit reason
(not rewrite it to ``max_iterations_reached``) and return the partial answer as the
final response so the parent gets the child's findings.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from agent import turn_finalizer as tf


def _agent(**kw):
    budget = SimpleNamespace(remaining=0, used=2, max_total=2)
    base = dict(
        max_iterations=2,
        iteration_budget=budget,
        quiet_mode=True,
        _delegation_request_budget_enforced=True,
        _delegation_hard_request_budget=2,
        _delegation_budget_exhausted=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _resolve(agent, *, messages, api_call_count=2):
    return tf._resolve_budget_fallback(
        agent,
        final_response=None,
        api_call_count=api_call_count,
        interrupted=False,
        failed=False,
        messages=messages,
        _turn_exit_reason="unknown",
        _pending_verification_response=None,
        _pending_verification_response_previewed=False,
        logger=logging.getLogger("test"),
    )


def test_turn_finalizer_delegation_budget_exit_keeps_partial_findings():
    messages = [
        {"role": "user", "content": "child task"},
        {"role": "assistant", "content": "partial findings so far"},
    ]
    final_response, exit_reason, preserved, interrupted = _resolve(_agent(), messages=messages)
    assert exit_reason == "budget_exhausted"
    assert final_response == "partial findings so far"
    assert preserved is False
    assert interrupted is False


def test_turn_finalizer_delegation_budget_exit_without_text_uses_placeholder():
    final_response, exit_reason, _preserved, _interrupted = _resolve(_agent(), messages=[], api_call_count=2)
    assert exit_reason == "budget_exhausted"
    assert "Delegation request/token budget exhausted after 2 API call(s)" in final_response
