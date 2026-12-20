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
_activated: "OrderedDict[str, set[str]]" = OrderedDict()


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


def gate_message(name: str) -> str:
    """Self-correcting refusal text: the exact tool_search call to run next."""
    example = 'tool_search({"exact_name": %s})' % json.dumps(name, ensure_ascii=False)
    return (
        f"Call tool_search first: {example} loads its schema and activates it; "
        f"then call {name} directly by name. Deferred (second-class) tools cannot be "
        "called before tool_search mentions them."
    )


def second_class_gate(session_key: Any, name: str, *, config: Any = None,
                      require_search_first: Optional[bool] = None) -> Optional[str]:
    """None when *name* may be called in this session; otherwise the gate message text.

    ``require_search_first: false`` turns the gate off (tiering/catalog stay active)."""
    if require_search_first is None:
        if config is not None:
            require_search_first = bool(getattr(config, "require_search_first", True))
        else:
            try:
                from tools.tool_search import load_config_readonly
                require_search_first = bool(load_config_readonly().require_search_first)
            except Exception:
                require_search_first = True
    if not require_search_first:
        return None
    if is_activated(session_key, name):
        return None
    return gate_message(name)


__all__ = [
    "activate",
    "activated_names",
    "clear_all",
    "gate_message",
    "is_activated",
    "normalize_session_key",
    "reset_session_activation",
    "second_class_gate",
    "session_key_of",
]
