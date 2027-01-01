"""Result-dedup hook and persisted-path recorder for the commit funnel.

Kept out of ``agent/tool_executor.py`` (a facade at its line cap): ``_commit_tool_result``
calls :func:`apply_result_dedup` before persistence and :func:`finish_result_dedup` after it.
"""

from __future__ import annotations

import logging
from typing import Any

from agent.tool_dispatch_helpers import _is_multimodal_tool_result
from tools.tool_result_storage import extract_persisted_path

logger = logging.getLogger(__name__)


def record_persisted_path_for_stub(agent, tool_call_id: str, function_result) -> None:
    """Record the spillover file path so a later result-reference stub can't dangle (best-effort)."""
    try:
        candidates = [function_result] if isinstance(function_result, str) else [
            function_result.get("text_summary"),
            *(p.get("text") for p in function_result.get("content") or [] if isinstance(p, dict)),
        ] if _is_multimodal_tool_result(function_result) else []
        path = next((p for p in map(extract_persisted_path, candidates) if p), None)
        if path:
            agent._tool_guardrails.record_persisted_result(tool_call_id, path)
    except Exception as exc:
        logger.debug("persisted-path record for result stub failed: %s", exc)


def apply_result_dedup(function_name: str, function_args: dict, effective_task_id: str,
                       function_result: Any, budget: Any, blocked: bool,
                       is_error: bool) -> tuple[Any, Any]:
    """Plan the dedup step for one result: ``(result_or_stub, plan_or_None)``. Never raises."""
    if blocked or is_error:
        return function_result, None
    try:
        from tools.result_dedup_dispatch import maybe_dedup_tool_result
        plan = maybe_dedup_tool_result(
            tool_name=function_name, args=function_args, task_id=effective_task_id,
            result=function_result, budget=budget, is_error=is_error)
    except Exception:  # health: allow BLE001 -- dedup bookkeeping must never break a tool result
        logger.debug("result dedup plan failed for %s", function_name, exc_info=True)
        return function_result, None
    if plan is not None and plan.replacement is not None:
        return plan.replacement, plan
    return function_result, plan


def finish_result_dedup(plan: Any, persisted_result: Any) -> None:
    """Complete the record step once the result's persisted form is known (best-effort)."""
    if plan is None:
        return
    try:
        plan.finalize(persisted_result)
    except Exception:  # health: allow BLE001 -- dedup bookkeeping must never break a tool result
        logger.debug("result dedup record failed", exc_info=True)
