"""Process-level activation table for second-class (deferred) tools.

A second-class tool's schema never enters ``tools[]``; tool_search/tool_describe
results are what bring its description into the conversation. This module holds
the per-session set of names those discovery calls have activated, so a direct
call is accepted only after the model has seen the tool mentioned:

* In-process only (no SQLite): the gateway keeps one process across turns
  (``agent.session_id`` is stable per session even though AIAgent is rebuilt);
  a process restart loses activation and the gate error itself tells the model
  to run tool_search again.
* Bounded LRU (``_MAX_SESSIONS``) with a lock: bridge dispatch runs on parallel
  tool-call threads.
* Activation never touches ``agent.tools`` or any tool-definition cache key —
  ``tools[]`` bytes stay frozen for prompt caching.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import Any, Iterable, Optional

_MAX_SESSIONS = 512

_lock = threading.Lock()
_activated: OrderedDict[str, set[str]] = OrderedDict()


def normalize_session_key(key: Any) -> str:
    return str(key or "")


def session_key_of(agent: Any) -> str:
    """Session identity for gate lookups: session_id, else task_id, else ""."""
    return normalize_session_key(
        getattr(agent, "session_id", None) or getattr(agent, "task_id", None) or "")


def activate(session_key: Any, names: Iterable[str]) -> list[str]:
    """Mark *names* active for the session; returns the newly activated names (order kept)."""
    key = normalize_session_key(session_key)
    incoming = list(dict.fromkeys(str(n) for n in names if n))
    if not incoming:
        return []
    with _lock:
        bucket = _activated.get(key)
        if bucket is None:
            bucket = set()
            _activated[key] = bucket
        new = [n for n in incoming if n not in bucket]
        bucket.update(new)
        _activated.move_to_end(key)
        while len(_activated) > _MAX_SESSIONS:
            _activated.popitem(last=False)
    return new


def is_activated(session_key: Any, name: str) -> bool:
    key = normalize_session_key(session_key)
    with _lock:
        bucket = _activated.get(key)
        return bool(bucket and name in bucket)


def activated_names(session_key: Any) -> frozenset[str]:
    key = normalize_session_key(session_key)
    with _lock:
        bucket = _activated.get(key)
        return frozenset(bucket) if bucket else frozenset()


def reset_session_activation(session_key: Any) -> None:
    """Clear one session's activations (/clear, /new, session reset)."""
    key = normalize_session_key(session_key)
    with _lock:
        _activated.pop(key, None)


def clear_all() -> None:
    """Drop every session's activations (tests / profile teardown)."""
    with _lock:
        _activated.clear()


def reachable_tool_names(agent: Any) -> set[str]:
    """Every tool this session can still call: ``valid_tool_names`` plus the deferred
    second-class names the tool-search bridge activates on demand.

    Capability gates (skills index, tool guidance, kanban completion, session-search
    retrieval) ask this instead of the visible ``tools[]`` slice: a deferred tool is one
    ``tool_search`` call away, and the system prompt is never rebuilt mid-session, so gating
    a block on the visible slice would delete it for the whole conversation.
    """
    names = set(getattr(agent, "valid_tool_names", None) or ())
    names.update(getattr(agent, "deferred_tool_names", None) or ())
    return names


def gate_message(name: str) -> str:
    """Self-correcting refusal text: the exact tool_search call to run next."""
    example = f'tool_search({{"exact_name": {json.dumps(name, ensure_ascii=False)}}})'
    return (
        f"Call tool_search first: {example} loads its schema and activates it; "
        f"then call {name} directly by name. Deferred (second-class) tools cannot be "
        "called before tool_search mentions them."
    )


def second_class_gate(session_key: Any, name: str, *, config: Any = None,
                      require_search_first: Optional[bool] = None) -> Optional[str]:
    """None when *name* may be called in this session; otherwise the gate message text.

    ``require_search_first: false`` turns the gate off (tiering/catalog stay active).
    A call without a session identity (empty ``session_key``: stateless display/RPC callers,
    the same calls ``_record_activation`` never activates for) is never refused: there is no
    activation table to consult, so the gate would refuse every deferred name forever."""
    if not normalize_session_key(session_key):
        return None
    if require_search_first is None:
        if config is not None:
            require_search_first = bool(getattr(config, "require_search_first", True))
        else:
            try:
                from tools.tool_search import load_config_readonly
                require_search_first = bool(load_config_readonly().require_search_first)
            except Exception:  # health: allow BLE001 -- an unreadable config keeps the gate on (the safe default)
                require_search_first = True
    if not require_search_first:
        return None
    if is_activated(session_key, name):
        return None
    return gate_message(name)



def direct_call_gate(
    function_name: str,
    *,
    session_key: Any,
    enabled_tools: Optional[Iterable[str]],
) -> Optional[tuple[str, str]]:
    """Refusal ``(error_message, error_type)`` for a direct call this session may not make.

    The dispatcher's gate for programmatic/external callers (execute_code RPC, session
    kernel, MCP host, plugins): ``error_type`` is ``"tool_hidden"`` for a tool hidden by
    config, or ``"tool_search_gate"`` for a second-class tool called before activation
    while the bridge is the session's tool surface. ``enabled_tools`` carries the session's
    declared tool names: a name declared inline (eager session, or a frozen window's note)
    is callable directly, and the bridge is active only when one of ``BRIDGE_TOOL_NAMES``
    is declared (``None`` = unknown, no listing was ever sent: not gated). Returns None when
    the call may proceed. A lookup failure fails open: the allow-list / unknown-name paths
    still answer.
    """
    try:
        from tools.tool_search import (
            BRIDGE_TOOL_NAMES,
            is_bridge_tool,
            is_deferrable_tool_name,
            is_hidden_tool_name,
            load_config_readonly,
        )
        if is_bridge_tool(function_name):
            return None
        gate_cfg = load_config_readonly()
        if is_hidden_tool_name(function_name, gate_cfg):
            return (f"Tool '{function_name}' is hidden in this session. Use the remaining tools.",
                    "tool_hidden")
        declared_names = set(enabled_tools) if enabled_tools is not None else None
        declared = declared_names is not None and function_name in declared_names
        # Unknown surface (None): fail open. The gate exists to stop a model calling a name
        # the bridge hid from *its* tools[]; a caller that cannot name the session's tools
        # (plugins, evals, direct API users) never received a listing, so refusing it would
        # break calls that upstream dispatch has always answered.
        bridge_active = declared_names is not None and bool(declared_names & set(BRIDGE_TOOL_NAMES))
        if not declared and bridge_active and is_deferrable_tool_name(function_name, gate_cfg):
            gate = second_class_gate(session_key, function_name, config=gate_cfg)
            if gate:
                return (gate, "tool_search_gate")
    except Exception:  # health: allow BLE001 -- fail open: the allow-list/unknown-name paths still answer
        return None
    return None


__all__ = [
    "activate",
    "activated_names",
    "clear_all",
    "direct_call_gate",
    "gate_message",
    "is_activated",
    "normalize_session_key",
    "reachable_tool_names",
    "reset_session_activation",
    "second_class_gate",
    "session_key_of",
]
