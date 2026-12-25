"""Post-tool-result gates: dedup reminder, exploration budget, and convergence gate.

Split out of ``agent/tool_executor.py`` to keep that module under the file-size ratchet.
"""
from __future__ import annotations

import logging
from typing import Any

from agent.convergence_gate import convergence_gate
from agent.exploration_budget import exploration_gate

logger = logging.getLogger("agent.tool_executor")


def apply_dedup_reminder(agent: Any, function_name: str, function_args: Any, result: Any) -> Any:
    """Append the dedup reminder when this step repeated a previous step's identical call."""
    tracker = getattr(agent, "_tool_dedup_tracker", None)
    if tracker is None or not isinstance(result, str):
        return result
    try:
        dedup = tracker.check_and_register(function_name, function_args)
    except Exception:  # health: allow BLE001 -- bookkeeping must never break a tool result
        logger.debug("tool dedup check failed for %s", function_name, exc_info=True)
        return result
    reminder = getattr(dedup, "reminder_text", None)
    return result + reminder if reminder else result


def apply_tool_gates(agent: Any, function_name: str, function_args: Any, result: Any) -> Any:
    """Run post-result dedup reminder, exploration budget, and convergence gate in order."""
    result = apply_dedup_reminder(agent, function_name, function_args, result)
    result = exploration_gate(agent, function_name, function_args, result)
    return convergence_gate(agent, function_name, function_args, result)
