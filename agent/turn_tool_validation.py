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
from agent.message_sanitization import (close_interrupted_tool_sequence, coalesce_tool_call_id,
                                          normalize_provider_tool_call_ids)
from agent.turn_failure_copy import site_copy, stamp_failure
from hermes_constants import FINISH_REASON_LENGTH
from tools.registry import tool_error

logger = logging.getLogger("agent.conversation_loop")


@dataclass
class ToolValidationVerdict:
    """Outcome of ``validate_tool_calls``.

    ``action``: ``"ok"`` (dispatch the calls), ``"continue"`` (re-issue the API call —
    error results / retry state were recorded) or ``"return"`` (terminal partial
    result in ``result``). ``mixed_invalid_batch`` is True when the batch contains BOTH
    valid and invalid/blocked tool names: only the invalid calls get error results, the
    valid ones run. ``blocked_results`` maps ``id(tool_call)`` to the gate message for
    second-class calls refused before tool_search activation (overrides the generic
    unknown-tool text in a mixed batch)."""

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


def _route_deferred_call(agent, tc) -> str:
    """Handle a direct call to a second-class tool by its real name.

    Returns ``"routed"`` (activated/allowed -> rewritten into the ``tool_call`` bridge), 
    ``"blocked"`` (deferred but not activated yet -> the caller records a role=tool error
    with the Call tool_search first hint; the name is left untouched) or ``"not_deferred"``
    (normal invalid-name path)."""
    from agent.tool_executor import _canonical_tool_name, _tool_search_scoped_names
    from tools.tool_search_catalog import TOOL_CALL_NAME

    # A tool frozen into this window's tools[] that the live registry dropped is handled as a
    # non-strike blocked call (unavailable message), never the invalid-name path.
    if _hidden_window_tool(agent, tc.function.name):
        return "blocked"
    if _unavailable_window_tool(agent, tc.function.name):
        return "blocked"
    # A legacy alias (``process``) names a deferred tool too, and hints still spell it that way.
    name = _canonical_tool_name(tc.function.name)
    if TOOL_CALL_NAME not in agent.valid_tool_names or name not in _tool_search_scoped_names(agent):
        return "not_deferred"
    args = tc.function.arguments or "{}"
    if isinstance(args, str):
        try:
            args = json.loads(args.strip() or "{}")
        except json.JSONDecodeError:
            return "not_deferred"
    if not isinstance(args, dict):
        return "not_deferred"
    from agent.tool_search_activation import second_class_gate, session_key_of
    from tools.tool_search import load_config_readonly
    config = load_config_readonly()
    if second_class_gate(session_key_of(agent), name, config=config):
        return "blocked"
    tc.function.name = TOOL_CALL_NAME
    tc.function.arguments = json.dumps({"calls": [{"name": name, "arguments": args}]}, ensure_ascii=False)
    agent._vprint(f"{agent.log_prefix}🔧 Routed deferred tool '{name}' through '{TOOL_CALL_NAME}'",
                  force=True, diagnostic=True)
    return "routed"



def _blocked_call_message(agent: Any, raw_name: str) -> str:
    """Error text for a direct call ``_route_deferred_call`` blocked: hidden/unavailable first, else the gate hint."""
    if hidden := _hidden_window_tool(agent, raw_name):
        return f"Tool '{hidden}' is hidden in this session. Use the remaining tools."
    if gone := _unavailable_window_tool(agent, raw_name):
        return (f"Tool '{gone}' is currently unavailable (server disconnected or removed). "
                "It was present when this compaction window's tools[] was frozen; the live "
                "registry no longer provides it. Use tool_search or the remaining tools.")
    from agent.tool_executor import _canonical_tool_name
    from agent.tool_search_activation import gate_message, session_key_of, second_class_gate
    blocked_name = _canonical_tool_name(raw_name)
    return second_class_gate(session_key_of(agent), blocked_name) or gate_message(blocked_name)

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
    except Exception:  # health: allow BLE001 -- canonical alias lookup is best-effort; the raw name is checked
        canonical = raw_name
    if canonical in hidden:
        return canonical
    try:
        from tools.tool_search import is_hidden_tool_name
        if is_hidden_tool_name(raw_name):
            return raw_name
        if canonical and is_hidden_tool_name(canonical):
            return canonical
    except Exception:  # health: allow BLE001, S110 -- hidden-name lookup failed; fall through to the normal routing
        pass
    return ""


def _accepted_window_added(agent: Any) -> set[str]:
    """Note-listed eager-mode tools that are still in the session's scoped live registry."""
    added = set(getattr(agent, "_window_added_tools", None) or ())
    if not added:
        return set()
    try:
        import model_tools
        from tools.tool_search import session_tool_names
        raw_defs = model_tools.get_tool_definitions(
            enabled_toolsets=getattr(agent, "enabled_toolsets", None),
            disabled_toolsets=getattr(agent, "disabled_toolsets", None),
            quiet_mode=True, skip_tool_search_assembly=True,
        ) or []
        scoped = session_tool_names(raw_defs)
        from tools.registry import registry
        from tools.tool_search import hidden_tool_names
        live = set(registry.get_all_tool_names())
        return (added & set(scoped) & live) - set(hidden_tool_names())
    except Exception:  # health: allow BLE001 -- scoped registry unavailable; accept nothing (never wrongly accept)
        return set()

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
    valid_names = set(agent.valid_tool_names)
    valid_names |= _accepted_window_added(agent)
    blocked_gate: dict[int, str] = {}

    def _verdict(action: str, result: Optional[dict[str, Any]] = None) -> ToolValidationVerdict:
        return ToolValidationVerdict(action=action, result=result, mixed_invalid_batch=_mixed_invalid_batch,
                                     blocked_results=dict(blocked_gate))

    # Uniquify duplicate tool-call ids BEFORE any downstream consumer: the
    # pre-API sanitizer keeps only the first call/result per id, and the desktop
    # binds each tool card to its call id. Some providers name every call
    # "call_0", so an id already used earlier in the session counts as taken.
    taken = {
        coalesce_tool_call_id(tc)
        for msg in messages if msg.get("role") == "assistant"
        for tc in msg.get("tool_calls") or ()
    }
    agent._uniquify_tool_call_ids(tool_calls, taken=taken)
    normalize_provider_tool_call_ids(tool_calls)

    # Repair mismatched tool names before validating (model hallucinations).
    repaired_ids = set()
    for tc in tool_calls:
        if tc.function.name not in valid_names:
            route = _route_deferred_call(agent, tc)
            if route == "routed":
                repaired_ids.add(id(tc))
                continue
            if route == "blocked":
                blocked_gate[id(tc)] = tool_error(_blocked_call_message(agent, tc.function.name))
                continue
            repaired = agent._repair_tool_call(tc.function.name)
            if repaired:
                agent._vprint(f"{agent.log_prefix}🔧 Auto-repaired tool name: '{tc.function.name}' -> '{repaired}'",
                              force=True, diagnostic=True)
                tc.function.name = repaired
                repaired_ids.add(id(tc))
    # Signed-thinking turns replay the native sidecar blocks, not tool_calls: every rename must reach them.
    if repaired_ids and (provider_data := getattr(assistant_message, "provider_data", None)):
        from agent.tool_call_batches import replace_native_tool_blocks
        replace_native_tool_blocks(provider_data, {coalesce_tool_call_id(tc): [tc] for tc in tool_calls
                                                   if id(tc) in repaired_ids})
    # Counted here, before any exit or normalization, so every emitted call is seen once as the model sent it.
    from hermes_cli.observability.shared_metrics_model import record_tool_call_quality
    record_tool_call_quality(agent, tool_calls, repaired_ids)
    invalid_tool_calls = [tc.function.name for tc in tool_calls if tc.function.name not in valid_names]
    true_invalid = [tc for tc in tool_calls
                    if tc.function.name not in valid_names and id(tc) not in blocked_gate]
    # Mixed batch: error-result ONLY the invalid calls and run the valid
    # ones; voiding the turn discards real work. Strikes advance only when a
    # turn has NO valid call, so a degenerate model still halts at 3.
    _mixed_invalid_batch = bool(invalid_tool_calls) and any(
        tc.function.name in valid_names for tc in tool_calls
    )
    if _mixed_invalid_batch:
        agent._invalid_tool_retries = 0
        _n_valid = sum(1 for tc in tool_calls if tc.function.name in valid_names)
        agent._buffer_vprint(
            f"⚠️  Invalid tool '{_preview_name(invalid_tool_calls[0])}' in batch — erroring that call, "
            f"executing {_n_valid} valid call(s)"
        )
    elif invalid_tool_calls:
        if true_invalid:
            agent._invalid_tool_retries += 1
            # Return helpful error to model — model can agent-correct next turn
            invalid_preview = _preview_name(true_invalid[0].function.name)
            agent._buffer_vprint(f"⚠️  Unknown tool '{invalid_preview}' — sending error to model for agent-correction ({agent._invalid_tool_retries}/3)")

            if agent._invalid_tool_retries >= 3:
                agent._flush_status_buffer()
                agent._vprint(f"{agent.log_prefix}❌ Max retries (3) for invalid tool calls exceeded. Stopping as partial.", force=True, diagnostic=True)
                agent._invalid_tool_retries = 0
                return _verdict("return", _partial_exit(
                    agent, messages, conversation_history, api_call_count,
                    f"Model generated invalid tool call: {invalid_preview}",
                ))
        else:
            # Blocked second-class calls are self-correctable: no invalid-name strike.
            agent._invalid_tool_retries = 0
            agent._buffer_vprint(
                "⚠️  Deferred tool call(s) blocked before tool_search — sending Call tool_search first hint")

        append_message(messages, agent._build_assistant_message(assistant_message, finish_reason))
        # See _invalid_tool_name_error_content for the blank-name anti-priming rationale (#47967).
        _append_tool_error_results(
            messages, tool_calls,
            lambda tc: (
                blocked_gate[id(tc)] if id(tc) in blocked_gate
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
