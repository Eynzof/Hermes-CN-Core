"""JSON-safe helpers for reading and annotating leading tool-result JSON objects.

Runtime advisory notices must ride INSIDE a tool result's JSON object so the
string stays machine-parseable (``json.loads``, exit-code analyzers, spill
bounding) instead of being concatenated as raw text after ``}``. Stdlib-only at
import time; gate imports inside :func:`apply_post_tool_gates` are lazy to avoid
a module-level cycle (the gates import :func:`attach_json_note` from here).
"""

from __future__ import annotations

import json
from typing import Any, Optional

_JSON_DECODER = json.JSONDecoder()


def leading_json_object(result: Any) -> Optional[tuple[dict, int, int]]:
    """The first JSON object of *result* as ``(payload, start, end)``, or None.

    Decodes only the leading JSON value so text another seam placed after the
    object never hides the result's fields.
    """
    if not isinstance(result, str):
        return None
    stripped = result.lstrip()
    start = len(result) - len(stripped)
    if not stripped.startswith("{"):
        return None
    try:
        payload, end = _JSON_DECODER.raw_decode(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload, start, start + end


def attach_json_note(result: Any, key: str, notice: Any) -> Any:
    """Attach *notice* under *key* inside *result*'s leading JSON object.

    Preserves any text already present after the JSON object (spliced after the
    re-serialized object, never dropped). Non-JSON strings keep the legacy
    paragraph append; non-string results pass through unchanged.
    """
    if not notice or not isinstance(result, str):
        return result
    parsed = leading_json_object(result)
    if parsed is None:
        return f"{result}\n\n{str(notice).strip()}"
    payload, start, end = parsed
    payload[key] = str(notice).strip()
    rendered = json.dumps(payload, ensure_ascii=False)
    return result[:start] + rendered + result[end:]


def apply_post_tool_gates(
    agent: Any,
    tool_name: str,
    args: Any,
    result: Any,
    dedup_reminder: str = "",
) -> Any:
    """Attach executor post-tool notices in order (dedup, exploration, convergence, self-test).

    Advisory notices attach inside the JSON object; only opt-in guardrail
    refusals replace the result with a JSON guardrail payload.
    """
    if dedup_reminder and isinstance(result, str):
        result = attach_json_note(result, "_dedup_reminder", dedup_reminder)
    from agent.convergence_gate import convergence_gate
    from agent.exploration_budget import exploration_gate
    from agent.self_confirming_tests import self_confirming_test_gate
    return self_confirming_test_gate(
        agent, tool_name, args,
        convergence_gate(agent, tool_name, args, exploration_gate(agent, tool_name, args, result)),
    )


__all__ = ["apply_post_tool_gates", "attach_json_note", "leading_json_object"]
