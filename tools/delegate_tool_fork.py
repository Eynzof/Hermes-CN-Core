"""Opt-in, request-only replay for persistent delegate_task children.

The child owns its normal transcript, compressor, permissions and lifecycle. Only the
model request sees the inherited rows. In particular, neither compaction nor a transcript
repair can adopt a parent row, and the parent's tool calls never enter a child's trace.
"""

from __future__ import annotations

import base64
import copy
import json
import zlib
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Iterator

from agent.message_sanitization import coalesce_tool_call_id
from agent.prompt_cache_scope import resolve_prompt_cache_scope_safe
from tools.delegate_tool_toolsets import DELEGATE_BLOCKED_TOOLS

_FORK_BRIEF = (
    "You are a forked subagent. Use the preceding conversation only as background. "
    "Execute ONLY the delegated task below and return the result to your parent. "
    "Some advertised tools are unavailable to subagents.\n\n"
)


def _snapshot(parent: Any) -> list[dict]:
    """Close pending tool calls on a copy, retaining even the first turn's user input.

    _persist_turn_start binds _session_messages to the turn's live OpenAI-format
    list. By dispatch it includes the assistant tool calls and possibly a partial
    set of results. Never invent a successful result.
    """
    from agent.message_metadata import without_persistence_fields

    live = getattr(parent, "_session_messages", None)
    if not isinstance(live, list) or not live:
        return []
    rows = []
    pending = {}
    for msg in live:
        if not isinstance(msg, dict):
            return []
        role = msg.get("role")
        if role == "tool":
            ident = str(msg.get("tool_call_id") or "").split("|", 1)[0]
            if ident not in pending:
                return []
            del pending[ident]
        elif pending:
            return []  # An incomplete *historical* round is not an in-flight tool call.
        elif role == "assistant":
            for call in msg.get("tool_calls") or ():
                ident = coalesce_tool_call_id(call)
                if not ident or ident in pending or not isinstance(call, dict):
                    return []
                pending[ident] = (call.get("function") or {}).get("name")
        # Keep replay hints, never the parent's DB addresses, CAS snapshots or row identities.
        row = dict(without_persistence_fields(msg))
        for field in ("timestamp", "display_kind", "display_metadata"):
            if field in msg:
                row[field] = msg[field]
        rows.append(copy.deepcopy(row))
    for ident, name in pending.items():
        rows.append({"role": "tool", "tool_call_id": ident, "name": name,
                     "content": "Pending in the parent conversation at the time of delegation."})
    if rows[-1].get("role") in ("tool", "user"):
        rows.append({"role": "assistant", "content": "Delegating a task from this conversation."})
    inherited = getattr(parent, "_delegate_fork_history", None)
    return copy.deepcopy(inherited) + rows if isinstance(inherited, list) else rows


def _incompatible(parent: Any, rt: dict, profile_home: Any) -> str | None:
    from agent.side_question_request import _agent_provider_refusal
    from tools.delegate_tool_config import _inherit_parent_endpoint, _normalized_runtime_url

    if profile_home is not None:
        return "profile_route"
    for key in ("provider", "model", "api_mode"):
        if not rt.get(key) or rt[key] != getattr(parent, key, None):
            return f"{key}_mismatch"
    live_url, _ = _inherit_parent_endpoint(parent, getattr(parent, "base_url", None), None)
    if _normalized_runtime_url(rt.get("base_url")) != _normalized_runtime_url(live_url):
        return "endpoint_mismatch"
    prompt = getattr(parent, "_cached_system_prompt", None)
    if not isinstance(prompt, str) or not prompt.strip():
        return "missing_system_prompt"
    if (not isinstance(getattr(parent, "tools", None), list)
            or not isinstance(getattr(parent, "session_start", None), datetime)
            or not getattr(parent, "session_id", None)):
        return "missing_parent_state"
    if any(not isinstance(t, dict) or not (t.get("function") or {}).get("name") for t in parent.tools):
        return "unsupported_tool_surface"
    if rt.get("acp_command") or _agent_provider_refusal(parent):
        return "unsupported_runtime"
    return None


def _capture(parent: Any, rt: dict, profile_home: Any) -> dict:
    from agent.background_review import _same_model_parity_kwargs

    reason = _incompatible(parent, rt, profile_home)
    history = [] if reason else _snapshot(parent)
    if not history:
        return {"mode": "isolated", "fork_fallback_reason": reason or "missing_or_invalid_history"}
    # Only prompt inputs belong in the private resume record. Never persist a live
    # runtime, credentials, request overrides or a base URL. Endpoint identity is
    # checked independently by the normal continuation path.
    return {"mode": "fork", "fork": {
        "messages": history, "system": parent._cached_system_prompt,
        "static": getattr(parent, "_cached_system_prompt_static", None),
        "tools": copy.deepcopy(parent.tools), "kwargs": copy.deepcopy(_same_model_parity_kwargs(parent)),
        "start": parent.session_start.isoformat(), "scope": resolve_prompt_cache_scope_safe(parent),
        "api_mode": rt["api_mode"], "model": rt["model"], "ttl": getattr(parent, "_cache_ttl", None),
        "cache_policy": {k: getattr(parent, k) for k in ("_use_prompt_caching", "_use_native_cache_layout")
                         if isinstance(getattr(parent, k, None), bool)},
        "backend": getattr(parent, "_delegation_backend", None),
        "codex_session": getattr(parent, "_delegate_codex_session", None) or parent.session_id,
    }}


def _restore(saved: str) -> dict:
    """A continue must never silently substitute the current caller's conversation."""
    try:
        return json.loads(zlib.decompress(base64.b64decode(saved)))
    except (ValueError, TypeError, zlib.error) as exc:
        raise ValueError("The original fork snapshot is unavailable. Spawn a new task instead.") from exc


def prepare_mode(parent: Any, rt: dict, profile_home: Any, mode: str | None, resume: dict | None) -> dict:
    """Resolve once before construction. The endpoint has already been checked on resume."""
    if mode != "fork":
        if resume and resume.get("fork_fallback_reason"):
            rt["prefill_messages"] = None
            return {"mode": "isolated", "fork_fallback_reason": resume["fork_fallback_reason"]}
        return {"mode": mode} if mode else {}
    from agent.background_review import _same_model_parity_kwargs

    if resume is None:
        state = _capture(parent, rt, profile_home)
    else:
        state = {"mode": "fork", "fork": _restore(resume.get("fork"))}
    # Do not send the caller's current prefill to another route or an older fork.
    rt["prefill_messages"] = None
    if fork := state.get("fork"):
        if (profile_home is not None or rt.get("acp_command") or rt["model"] != fork["model"]
                or rt["api_mode"] != fork["api_mode"]):
            raise ValueError("The fork's original route is no longer available. Spawn a new task instead.")
        # Pass only the parity helper's explicit constructor options, even after a restart.
        rt.update(_same_model_parity_kwargs(SimpleNamespace(**copy.deepcopy(fork["kwargs"]))))
        # A provider error must not replay the parent's private history to another backend.
        rt["fallback_model"] = []
    return state


def verify_fork_route(child: Any, rt: dict) -> None:
    """Construction can re-resolve a provider. Never replay to a different destination."""
    from tools.delegate_tool_config import _inherit_parent_endpoint, _normalized_runtime_url

    live_url, _ = _inherit_parent_endpoint(child, child.base_url, None)
    if (any(getattr(child, key) != rt[key] for key in ("provider", "model", "api_mode"))
            or _normalized_runtime_url(live_url) != _normalized_runtime_url(rt["base_url"])):
        raise ValueError("Fork route changed during initialization. Retry with mode='isolated' and explicit context.")


def install_fork(child: Any, state: dict) -> None:
    """Take the isolated child's capabilities BEFORE replacing its advertised tools."""
    from agent.background_review import _inherit_parent_tool_surface
    from agent.tool_executor_tool_search import _tool_search_scoped_names

    fork = state["fork"]
    allowed = set(child.valid_tool_names)
    if "tool_call" in allowed:
        allowed.update(_tool_search_scoped_names(child))
    blocked = DELEGATE_BLOCKED_TOOLS | {"cronjob"}
    if child._delegate_role == "orchestrator":
        blocked = blocked - {"delegate_task"}
    # A root may continue a grandchild. Re-resolve current permissions but never
    # promote a former leaf or admit newly connected tools on the saved surface.
    allowed.difference_update(blocked)
    if "allowed" in fork:
        allowed.intersection_update(fork["allowed"])
    fork["allowed"] = sorted(allowed)
    child._delegate_allowed_tools = frozenset(allowed)
    child._delegate_fork_history = fork["messages"]
    child._cached_system_prompt = fork["system"]
    child._cached_system_prompt_static = fork["static"]
    child.session_start = datetime.fromisoformat(fork["start"])
    child._inherited_cache_scope = fork["scope"]
    child._delegate_codex_session = fork["codex_session"]
    if fork["ttl"]:
        child._cache_ttl = fork["ttl"]
    for attr in ("_use_prompt_caching", "_use_native_cache_layout"):
        if attr in fork["cache_policy"]:
            setattr(child, attr, fork["cache_policy"][attr])
    if fork["backend"]:
        child._delegation_backend = fork["backend"]
    _inherit_parent_tool_surface(child, SimpleNamespace(tools=fork["tools"]))
    child._skip_mcp_refresh = True
    # Both the bounded in-process registry and the JSON ledger keep this copy.
    # Pack once, outside the DB lock, so checkpoints never re-encode a long history.
    snapshot = json.dumps(fork, separators=(",", ":"), default=str).encode("ascii")
    state["fork"] = base64.b64encode(zlib.compress(snapshot, level=1)).decode("ascii")


def child_mode(child: Any) -> dict:
    """Additive result metadata only for calls that opted into the parameter."""
    spec = getattr(child, "_delegate_resume", None)
    if not isinstance(spec, dict):
        return {}
    return {k: spec[k] for k in ("mode", "fork_fallback_reason") if k in spec}


def fork_brief(child: Any, brief: str) -> str:
    return _FORK_BRIEF + brief if isinstance(getattr(child, "_delegate_fork_history", None), list) else brief


@contextmanager
def child_tool_scope(child: Any) -> Iterator[None]:
    allowed = getattr(child, "_delegate_allowed_tools", None)
    if not isinstance(allowed, frozenset):
        yield
        return
    from agent.delegation_context import fork_tool_permissions
    from hermes_cli.plugins import set_thread_tool_whitelist, clear_thread_tool_whitelist
    from tools.thread_context import _get_tool_whitelist, _set_tool_whitelist

    previous = _get_tool_whitelist()
    with fork_tool_permissions(allowed) as message:
        set_thread_tool_whitelist(set(allowed), deny_msg_fmt=message)
        try:
            yield
        finally:
            clear_thread_tool_whitelist()
            if previous is not None:
                _set_tool_whitelist(previous)
