"""Session reachability and direct-call gate for Tool Search / exposure control.

Provides:
* :func:`reachable_tool_names`: every tool a session can call — ``valid_tool_names`` (visible
  in ``tools[]``) plus ``deferred_tool_names`` (reachable on demand via ``tool_search`` /
  ``tool_call``). Capability gates (skills index, tool guidance, kanban completion, skill
  review nudge) consult this instead of only the visible slice.
* :func:`direct_call_gate`: refuses programmatic / direct calls to tools hidden by
  ``tools.tool_search.hidden`` or ``tools.tool_search.exposure: {name: hidden}``.
* In-process per-session activation tracking (bounded LRU, thread-safe) for callers/tests
  tracking deferred-tool discovery without mutating ``tools[]`` bytes.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Iterable, Optional

_MAX_SESSIONS = 512

_lock = threading.Lock()
_activated: OrderedDict[str, set[str]] = OrderedDict()


def normalize_session_key(key: Any) -> str:
    return str(key or "")


def session_key_of(agent: Any) -> str:
    """Session identity for activation lookups: session_id, else task_id, else ""."""
    return normalize_session_key(
        getattr(agent, "session_id", None) or getattr(agent, "task_id", None) or ""
    )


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
    """Every tool this session can call: ``valid_tool_names`` plus ``deferred_tool_names``.

    Capability gates (skills index, tool guidance, kanban completion, skill review nudges)
    ask this instead of only the visible ``tools[]`` slice: a deferred tool is reachable on
    demand through the bridge, and the system prompt is never rebuilt mid-session.
    """
    names: set[str] = {str(n) for n in (getattr(agent, "valid_tool_names", None) or ()) if n}
    names.update(str(n) for n in (getattr(agent, "deferred_tool_names", None) or ()) if n)
    return names


def sync_deferred_tool_names(
    agent: Any,
    enabled_toolsets: Any = None,
    disabled_toolsets: Any = None,
) -> frozenset[str]:
    """Compute and attach ``agent.deferred_tool_names`` for the session's current toolsets."""
    from tools.schemas import deferred_tool_names as _deferred_tool_names  # health: allow PLC0415 -- avoid cycle at module load
    from tools.toolsets import agent_tool_drops  # health: allow PLC0415 -- avoid cycle at module load

    visible = set(getattr(agent, "valid_tool_names", None) or ())
    dropped = agent_tool_drops(agent)
    deferred = frozenset(
        name for name in _deferred_tool_names(
            enabled_toolsets=enabled_toolsets,
            disabled_toolsets=disabled_toolsets,
            quiet_mode=True,
        )
        if name not in visible and name not in dropped
    )
    agent.deferred_tool_names = deferred
    return deferred


def direct_call_gate(
    function_name: str,
    *,
    session_key: Any = None,
    enabled_tools: Optional[Iterable[str]] = None,
) -> Optional[tuple[str, str]]:
    """Refusal ``(error_message, error_type)`` for a direct call this session may not make.

    Currently enforces ``tools.tool_search.hidden`` / ``exposure: hidden`` across all direct
    and programmatic dispatchers (``tools.calls.handle_function_call``, ``execute_code`` RPC,
    plugins). Returns ``None`` when the call may proceed; lookup failures fail open so the
    allow-list / unknown-name paths still answer.
    """
    _ = (session_key, enabled_tools)
    try:
        from tools.deferral import is_bridge_tool, is_hidden_tool_name, load_config_readonly

        if is_bridge_tool(function_name):
            return None
        gate_cfg = load_config_readonly()
        if is_hidden_tool_name(function_name, gate_cfg):
            return (
                f"Tool '{function_name}' is hidden in this session. Use the remaining tools.",
                "tool_hidden",
            )
    except Exception:  # health: allow BLE001 -- fail open: allow-list/unknown-name paths still answer
        return None
    return None


__all__ = [
    "activate",
    "activated_names",
    "clear_all",
    "direct_call_gate",
    "is_activated",
    "normalize_session_key",
    "reachable_tool_names",
    "reset_session_activation",
    "session_key_of",
]
