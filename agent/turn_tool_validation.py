"""Tool-call validation for the conversation turn loop: unknown tool names (with
auto-repair and the 3-strike partial exit) and malformed JSON arguments (retry, then
recovery tool results).

Role alternation is preserved on every path: an invalid batch is answered with tool-role
error results (never a user message), and the exits close any open tool-result tail
(#48879). Nothing here imports ``agent.conversation_loop`` at module level (cycle).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from agent.message_metadata import append_message
from agent.message_sanitization import close_interrupted_tool_sequence, normalize_provider_tool_call_ids
from session_rules.turns import coalesce_tool_call_id
from agent.turn_failure_copy import site_copy, stamp_failure
from hermes_constants import FINISH_REASON_LENGTH

logger = logging.getLogger("agent.conversation_loop")


@dataclass
class ToolValidationVerdict:
    """Outcome of ``validate_tool_calls``.

    ``action``: ``"ok"`` (dispatch the calls), ``"continue"`` (re-issue the API call —
    error results / retry state were recorded) or ``"return"`` (terminal partial
    result in ``result``). ``mixed_invalid_batch`` is True when the batch contains BOTH
    valid and unknown tool names: only the invalid calls get error results, the valid
    ones run."""

    action: str
    result: Optional[dict[str, Any]]
    mixed_invalid_batch: bool
    blocked_results: dict[int, str] = field(default_factory=dict)


def _preview_name(name: str) -> str:
    return name[:80] + "..." if len(name) > 80 else name


def _append_tool_error_results(messages, tool_calls, content_for) -> None:
    """One tool-role result per call so every tool_call keeps a matching result."""
    for tc in tool_calls:
        append_message(messages, {
            "role": "tool",
            "name": tc.function.name,
            "tool_call_id": coalesce_tool_call_id(tc),
            "content": content_for(tc),
        })


def _route_deferred_call(agent, tc) -> bool:
    """Rewrite a call to a deferred tool by its real name into the ``tool_call`` bridge call, so
    the executor's scope check, schema probe and hooks run on it as on a model-written one."""
    from agent.tool_executor import _canonical_tool_name, _tool_search_scoped_names
    from tools.tool_search_catalog import TOOL_CALL_NAME

    # A legacy alias (``process``) names a deferred tool too, and hints still spell it that way.
    name = _canonical_tool_name(tc.function.name)
    if TOOL_CALL_NAME not in agent.valid_tool_names or name not in _tool_search_scoped_names(agent):
        return False
    args = tc.function.arguments or "{}"
    if isinstance(args, str):
        try:
            args = json.loads(args.strip() or "{}")
        except json.JSONDecodeError:
            return False
    if not isinstance(args, dict):
        return False
    tc.function.name = TOOL_CALL_NAME
    tc.function.arguments = json.dumps({"calls": [{"name": name, "arguments": args}]}, ensure_ascii=False)
    agent._vprint(f"{agent.log_prefix}🔧 Routed deferred tool '{name}' through '{TOOL_CALL_NAME}'",
                  force=True, diagnostic=True)
    return True


def _partial_exit(agent, messages, conversation_history, api_call_count, final_response: str) -> dict[str, Any]:
    """Terminal partial result. Prior retries or an earlier tool batch leave a tool-result
    tail; close it as interrupt aborts do so the next turn is not tool→user (#48879).
    This path never reaches finalize_turn, so persist here."""
    close_interrupted_tool_sequence(messages, final_response)
    agent._persist_session(messages, conversation_history)
    return stamp_failure({
        "final_response": final_response,
        "messages": messages,
        "api_calls": api_call_count,
        "completed": False,
        "partial": True,
        "error": final_response,
    }, "truncated", True)


def _unavailable_window_tool(agent: Any, raw_name: str) -> str:
    """Name of a tool that was in the frozen tools[] snapshot but left the live registry ("" otherwise)."""
    from agent.mcp_tools_delta import unavailable_in_window
    if unavailable_in_window(agent, raw_name):
        return raw_name
    from agent.tool_executor import _canonical_tool_name
    canonical = _canonical_tool_name(raw_name)
    return canonical if canonical and unavailable_in_window(agent, canonical) else ""


def _hidden_window_tool(agent: Any, raw_name: str) -> str:
    """Name of a tool hidden in this session (hidden list / exposure: hidden), else ""."""
    hidden = set(getattr(agent, "_window_hidden_tools", None) or ())
    if raw_name in hidden:
        return raw_name
    try:
        from agent.tool_executor import _canonical_tool_name
        canonical = _canonical_tool_name(raw_name)
    except Exception:  # health: allow BLE001 -- canonical alias lookup is best-effort; raw name is still checked
        canonical = raw_name
    if canonical in hidden:
        return canonical
    try:
        from tools.deferral import is_hidden_tool_name
        if is_hidden_tool_name(raw_name):
            return raw_name
        if canonical and is_hidden_tool_name(canonical):
            return canonical
    except Exception:  # health: allow BLE001 -- hidden-name lookup failed; fall through to normal routing
        logger.debug("hidden tool lookup failed", exc_info=True)
    return ""


def _accepted_window_added(agent: Any) -> set[str]:
    """Note-listed eager-mode tools that are still in the session's scoped live registry."""
    added: set[str] = {str(n) for n in (getattr(agent, "_window_added_tools", None) or ()) if n}
    if not added:
        return set()
    try:
        from tools import schemas as tool_schemas
        from tools.deferral import hidden_tool_names, session_tool_names
        from tools.registry import registry

        raw_defs = tool_schemas.get_tool_definitions(
            enabled_toolsets=getattr(agent, "enabled_toolsets", None),
            disabled_toolsets=getattr(agent, "disabled_toolsets", None),
            quiet_mode=True, skip_tool_search_assembly=True,
        ) or []
        scoped = set(session_tool_names(raw_defs))
        live = set(registry.get_all_tool_names())
        return (added & scoped & live) - set(hidden_tool_names())
    except Exception:  # health: allow BLE001 -- scoped registry unavailable; accept nothing
        return set()


def _collect_window_blocks(agent: Any, tool_calls: list[Any]) -> dict[int, str]:
    """Non-strike refusals for tools hidden by config or removed after tools[] was frozen."""
    from tools.registry import tool_error

    blocked: dict[int, str] = {}
    for tc in tool_calls:
        raw_name = tc.function.name
        if hidden := _hidden_window_tool(agent, raw_name):
            blocked[id(tc)] = tool_error(
                f"Tool '{hidden}' is hidden in this session. Use the remaining tools."
            )
        elif gone := _unavailable_window_tool(agent, raw_name):
            blocked[id(tc)] = tool_error(
                f"Tool '{gone}' is currently unavailable (removed after this compaction window's tools[] was frozen). "
                "Use the remaining tools."
            )
    return blocked


def _repair_and_route_tool_calls(
    agent: Any, assistant_message: Any, tool_calls: list[Any], valid_names: set[str], blocked_gate: dict[int, str],
) -> set[int]:
    """Route deferred calls and auto-repair misspelled names; sync native replay blocks."""
    repaired_ids: set[int] = set()
    for tc in tool_calls:
        if id(tc) in blocked_gate or tc.function.name in valid_names:
            continue
        if _route_deferred_call(agent, tc):
            repaired_ids.add(id(tc))
            continue
        repaired = agent._repair_tool_call(tc.function.name)
        if repaired:
            agent._vprint(f"{agent.log_prefix}🔧 Auto-repaired tool name: '{tc.function.name}' -> '{repaired}'",
                          force=True, diagnostic=True)
            tc.function.name = repaired
            repaired_ids.add(id(tc))
    if repaired_ids and (provider_data := getattr(assistant_message, "provider_data", None)):
        from agent.tool_call_batches import replace_native_tool_blocks
        replace_native_tool_blocks(provider_data, {coalesce_tool_call_id(tc): [tc] for tc in tool_calls
                                                   if id(tc) in repaired_ids})
    return repaired_ids


def validate_tool_calls(
    agent: Any, assistant_message: Any, finish_reason: str, *, messages: list[dict[str, Any]],
    conversation_history: Any, api_call_count: int, effective_task_id: Any,
) -> ToolValidationVerdict:
    """Validate ``assistant_message.tool_calls`` in place (ids uniquified, names
    repaired, dict/empty args normalized to JSON strings). Strikes for invalid names
    advance only when a turn has NO valid call, so a degenerate model still halts at
    3; args cut off mid-stream (routers rewrite ``length`` → ``tool_calls``) are refused
    outright rather than retried."""
    from agent.conversation_loop import _invalid_tool_name_error_content

    tool_calls = assistant_message.tool_calls
    valid_names = set(agent.valid_tool_names) | _accepted_window_added(agent)
    blocked_gate = _collect_window_blocks(agent, tool_calls)
    _mixed_invalid_batch = False

    def _verdict(action: str, result: Optional[dict[str, Any]] = None) -> ToolValidationVerdict:
        return ToolValidationVerdict(
            action=action, result=result, mixed_invalid_batch=_mixed_invalid_batch,
            blocked_results=dict(blocked_gate),
        )

    # Uniquify duplicate tool-call ids BEFORE any downstream consumer: the
    # pre-API sanitizer keeps only the first call/result per id, and the desktop
    # binds each tool card to its call id. Some providers name every call
    # "call_0", so an id already used earlier in the session counts as taken.
    taken = {
        coalesce_tool_call_id(tc)
        for msg in messages if msg.get("role") == "assistant"
        for tc in msg.get("tool_calls") or ()
    }
    prefix = getattr(agent, "_delegate_fork_history", None)
    if isinstance(prefix, list):
        taken.update(coalesce_tool_call_id(tc) for msg in prefix for tc in msg.get("tool_calls") or ())
    agent._uniquify_tool_call_ids(tool_calls, taken=taken)
    normalize_provider_tool_call_ids(tool_calls)
    # Normalization can turn a provider id into a digest already used by an
    # earlier turn. Repair against persisted history again in that namespace.
    agent._uniquify_tool_call_ids(tool_calls, taken=taken)

    # Repair mismatched tool names before validating (model hallucinations).
    repaired_ids = _repair_and_route_tool_calls(agent, assistant_message, tool_calls, valid_names, blocked_gate)
    # Counted here, before any exit or normalization, so every emitted call is seen once as the model sent it.
    from hermes_cli.observability.shared_metrics_model import record_tool_call_quality
    record_tool_call_quality(agent, tool_calls, repaired_ids)
    invalid_tool_calls = [
        tc.function.name for tc in tool_calls
        if id(tc) not in blocked_gate and tc.function.name not in valid_names
    ]
    runnable_calls = [
        tc for tc in tool_calls
        if id(tc) not in blocked_gate and tc.function.name in valid_names
    ]
    # Non-punitive window/hidden blocks with no runnable or invalid calls: answer directly without advancing strikes.
    if blocked_gate and not runnable_calls and not invalid_tool_calls:
        agent._invalid_tool_retries = 0
        append_message(messages, agent._build_assistant_message(assistant_message, finish_reason))
        _append_tool_error_results(messages, tool_calls, lambda tc: blocked_gate[id(tc)])
        return _verdict("continue")
    # Mixed batch: error-result ONLY the invalid/blocked calls and run the valid
    # ones; voiding the turn discards real work. Strikes advance only when a
    # turn has NO valid call, so a degenerate model still halts at 3.
    _mixed_invalid_batch = bool(invalid_tool_calls or blocked_gate) and bool(runnable_calls)
    if _mixed_invalid_batch:
        agent._invalid_tool_retries = 0
        _n_valid = len(runnable_calls)
        if invalid_tool_calls:
            agent._buffer_vprint(
                f"⚠️  Unknown tool '{_preview_name(invalid_tool_calls[0])}' in batch — erroring that call, "
                f"executing {_n_valid} valid call(s)"
            )
    elif invalid_tool_calls:
        agent._invalid_tool_retries += 1
        # Return helpful error to model — model can agent-correct next turn
        invalid_preview = _preview_name(invalid_tool_calls[0])
        agent._buffer_vprint(f"⚠️  Unknown tool '{invalid_preview}' — sending error to model for agent-correction ({agent._invalid_tool_retries}/3)")

        if agent._invalid_tool_retries >= 3:
            agent._flush_status_buffer()
            agent._vprint(f"{agent.log_prefix}❌ Max retries (3) for invalid tool calls exceeded. Stopping as partial.", force=True, diagnostic=True)
            agent._invalid_tool_retries = 0
            return _verdict("return", _partial_exit(
                agent, messages, conversation_history, api_call_count,
                f"Model generated invalid tool call: {invalid_preview}",
            ))

        append_message(messages, agent._build_assistant_message(assistant_message, finish_reason))
        # See _invalid_tool_name_error_content for the blank-name anti-priming rationale (#47967).
        _append_tool_error_results(
            messages, tool_calls,
            lambda tc: (
                blocked_gate[id(tc)]
                if id(tc) in blocked_gate
                else _invalid_tool_name_error_content(tc.function.name, valid_names)
                if tc.function.name not in valid_names
                else "Skipped: another tool call in this turn used an invalid name. Please retry this tool call."
            ),
        )
        return _verdict("continue")
    # Reset retry counter on successful tool call validation
    agent._invalid_tool_retries = 0

    # Validate tool call arguments are valid JSON; empty strings become empty
    # objects (common model quirk).
    invalid_json_args = []
    for tc in tool_calls:
        args = tc.function.arguments
        if isinstance(args, (dict, list)):
            tc.function.arguments = json.dumps(args)
            continue
        if args is not None and not isinstance(args, str):
            tc.function.arguments = args = str(args)
        if not args or not args.strip():
            tc.function.arguments = "{}"
            continue
        try:
            json.loads(args)
        except json.JSONDecodeError as e:
            # A mixed-batch invalid-name call never executes (error result later);
            # don't let its broken args trigger the whole-turn JSON retry.
            if not (_mixed_invalid_batch and tc.function.name not in valid_names):
                invalid_json_args.append((tc.function.name, str(e)))

    if invalid_json_args:
        invalid_names = {n for n, _ in invalid_json_args}
        # Routers may rewrite finish_reason "length" → "tool_calls", hiding
        # truncation; args not ending in } or ] (stripped) were cut off
        # mid-stream.
        _truncated = any(
            not (tc.function.arguments or "").rstrip().endswith(("}", "]"))
            for tc in tool_calls if tc.function.name in invalid_names
        )
        if _truncated:
            agent._vprint(
                f"{agent.log_prefix}⚠️  Truncated tool call arguments detected "
                f"(finish_reason={finish_reason!r}) — refusing to execute.",
                force=True, diagnostic=True,
            )
            agent._invalid_json_retries = 0
            agent._cleanup_task_resources(effective_task_id)
            # Blame the output cap only when the model reported one; otherwise the args
            # were cut by a stream break or a router rewriting finish_reason (#91717).
            _copy = (
                site_copy("truncated") if finish_reason == FINISH_REASON_LENGTH
                else site_copy("truncated_unreported")
            )
            return _verdict("return", _partial_exit(
                agent, messages, conversation_history, api_call_count, _copy,
            ))

        agent._invalid_json_retries += 1
        tool_name, error_msg = invalid_json_args[0]
        agent._buffer_vprint(f"⚠️  Invalid JSON in tool call arguments for '{tool_name}': {error_msg}")

        if agent._invalid_json_retries < 3:
            agent._buffer_vprint(f"🔄 Retrying API call ({agent._invalid_json_retries}/3)...")
            # Don't add anything to messages, just retry the API call
            return _verdict("continue")
        # Instead of returning partial, inject tool error results so the model can recover.
        # Using tool results (not user messages) preserves role alternation.
        agent._buffer_vprint("⚠️  Injecting recovery tool results for invalid JSON...")
        agent._invalid_json_retries = 0  # Reset for next attempt
        # Append the assistant message with its (broken) tool_calls, then one
        # error result per call.
        append_message(messages, agent._build_assistant_message(assistant_message, finish_reason))

        def _json_error_result(tc) -> str:
            if tc.function.name not in invalid_names:
                return "Skipped: other tool call in this response had invalid JSON."
            err = next(e for n, e in invalid_json_args if n == tc.function.name)
            return (
                f"Error: Invalid JSON arguments. {err}. "
                f"For tools with no required parameters, use an empty object: {{}}. "
                f"Please retry with valid JSON."
            )

        _append_tool_error_results(messages, tool_calls, _json_error_result)
        return _verdict("continue")

    # Reset retry counter on successful JSON validation
    agent._invalid_json_retries = 0
    return _verdict("ok")
