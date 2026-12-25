"""Compaction-window tools[] freeze and cumulative MCP/registry delta notices.

The assembled ``tools[]`` array heads every request, so any moved byte re-prefills the whole
conversation prefix. Once the first response of a compaction window has been accepted the
array is frozen: registry changes (an MCP server connecting/disconnecting, a tool schema edit, a
plugin going live) never rewrite ``agent.tools`` mid-window. Instead
:func:`stage_tools_index_note` compares the frozen snapshot with the live definition list and
stages one cumulative trailing user-message note behind the cached prefix, mirroring
``agent/skills_index_delta.py``. Unfreezing happens only at a compaction boundary, an explicit
``/reload-mcp``, or a model switch (``invalidate_system_prompt`` clears the window state; the
next answered turn freezes a fresh snapshot).

The note is mode-aware: with the tool-search bridge active it names tool_search/tool_call/
tool_describe; in eager mode it carries compact signatures, never names bridge tools that do not
exist in the session, and the listed direct calls are accepted by turn validation.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Iterable

logger = logging.getLogger("run_agent")

_NOTE_PREFIX = "[System: The available tools changed after this compaction window's tools[] was frozen."
_ADDED_HEAD = "Newly available (search for them with tool_search, then call via tool_call):"
_ADDED_HEAD_EAGER = "Newly available — call directly by name:"
_REMOVED_HEAD = 'No longer available (calls return an "unavailable" error):'
_CHANGED_HEAD = "Schema changed (retrieve the current schema with tool_describe; invoke with tool_call):"
_CHANGED_HEAD_EAGER = "Schema changed — call the new signature below:"
_ACCURATE_AGAIN = " The tools listed in this conversation's tool array are accurate again; earlier tool-change notes are superseded."
_TRAILER = "The tools listed above are the complete difference between your tool list and the live registry."
_OVERFLOW_HINT = "; ask the user to reload tools"

_FALSE_STRINGS = {"false", "0", "no", "off", "none", ""}


def _def_name(tool_def: Any) -> str:
    if not isinstance(tool_def, dict):
        return ""
    fn = tool_def.get("function")
    return str(fn.get("name") or "") if isinstance(fn, dict) else ""


def snapshot_from_defs(defs: Iterable[Any]) -> dict[str, str]:
    """``{tool_name: sha256(canonical function schema)[:12]}`` for a tool-defs list."""
    out: dict[str, str] = {}
    for tool_def in defs or []:
        name = _def_name(tool_def)
        if not name:
            continue
        schema = tool_def.get("function") or {}
        try:
            blob = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            blob = str(schema)
        out[name] = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    return out


def freeze_per_compaction_window_enabled() -> bool:
    """``tools.freeze_per_compaction_window`` (default True, fail-open on config errors)."""
    try:
        from hermes_cli.config import load_config  # health: allow PLC0415 -- avoid config import cycle at module load

        tools_cfg = (load_config() or {}).get("tools")
        raw = tools_cfg.get("freeze_per_compaction_window", True) if isinstance(tools_cfg, dict) else True
    except Exception:  # health: allow BLE001 -- an unreadable config keeps the freeze on (the safe default)
        return True
    if isinstance(raw, str):
        return raw.strip().lower() not in _FALSE_STRINGS
    return bool(raw)


def is_window_frozen(agent: Any) -> bool:
    return bool(getattr(agent, "_window_tools_frozen", False))


def _agent_tool_names(agent: Any) -> set[str]:
    names: set[str] = {str(n) for n in (getattr(agent, "valid_tool_names", None) or ()) if n}
    names.update(n for n in map(_def_name, getattr(agent, "tools", None) or []) if n)
    return names


def _infer_bridge_active(agent: Any) -> bool:
    try:
        from tools.tool_search_catalog import BRIDGE_TOOL_NAMES

        return bool(_agent_tool_names(agent) & set(BRIDGE_TOOL_NAMES))
    except Exception:  # health: allow BLE001 -- bridge inference is best-effort; unknown mode renders eager note
        return False


def _hidden_names_from_config() -> frozenset[str]:
    try:
        from tools.deferral import hidden_tool_names  # health: allow PLC0415 -- keep deferral lazy on non-frozen turns

        return frozenset(hidden_tool_names())
    except Exception:  # health: allow BLE001 -- hidden-name lookup is best-effort; unreadable config hides nothing
        return frozenset()


def _registry_backed_snapshot_names(snapshot: dict[str, str]) -> frozenset[str]:
    """Names in *snapshot* backed by ``tools.registry`` at freeze time (excludes bridge/synthetic tools)."""
    try:
        from tools.registry import registry
        from tools.tool_search_catalog import BRIDGE_TOOL_NAMES

        live = set(registry.get_all_tool_names())
        return frozenset((set(snapshot) & live) - set(BRIDGE_TOOL_NAMES))
    except Exception:  # health: allow BLE001 -- registry probe only; best-effort freeze record
        return frozenset()


def freeze_window_tools(agent: Any, *, bridge_active: bool | None = None) -> bool:
    """Capture the tools[] snapshot for a compaction window (idempotent; no-op when disabled)."""
    if is_window_frozen(agent):
        return False
    if not freeze_per_compaction_window_enabled():
        return False
    agent._window_tools_frozen = True
    agent._window_tools_snapshot = snapshot_from_defs(getattr(agent, "tools", None) or [])
    agent._window_registry_tools = _registry_backed_snapshot_names(agent._window_tools_snapshot)
    agent._window_removed_tools = frozenset()
    agent._window_bridge_active = _infer_bridge_active(agent) if bridge_active is None else bool(bridge_active)
    agent._window_added_tools = frozenset()
    agent._window_hidden_tools = _hidden_names_from_config()
    if not isinstance(getattr(agent, "_mcp_tools_told", None), tuple):
        agent._mcp_tools_told = None
    if not isinstance(getattr(agent, "_mcp_tools_note", None), str):
        agent._mcp_tools_note = None
    return True


def unfreeze_window_tools(agent: Any) -> None:
    """Forget the frozen tools[] snapshot (compaction boundary, reload, model switch)."""
    agent._window_tools_frozen = False
    agent._window_tools_snapshot = {}
    agent._window_registry_tools = frozenset()
    agent._window_removed_tools = frozenset()
    agent._window_bridge_active = False
    agent._window_added_tools = frozenset()
    agent._window_hidden_tools = frozenset()
    agent._mcp_tools_note = None
    agent._mcp_tools_told = None


def _diff(stored: dict[str, str], current: dict[str, str]) -> tuple[list[str], list[str], list[str]]:
    stored_names, current_names = set(stored), set(current)
    added = sorted(current_names - stored_names)
    removed = sorted(stored_names - current_names)
    changed = sorted(n for n in stored_names & current_names if stored[n] != current[n])
    return added, removed, changed


def _bridge_active(agent: Any) -> bool:
    active = getattr(agent, "_window_bridge_active", None)
    if isinstance(active, bool):
        return active
    return _infer_bridge_active(agent)


def _signature_budget_chars(agent: Any) -> int:
    window = 0
    for holder in (getattr(agent, "context_compressor", None), agent):
        value = getattr(holder, "context_length", None) if holder is not None else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            window = value
            break
    tokens = 2000
    if window > 0:
        tokens = min(tokens, int(0.15 * window))
    return max(200, tokens * 4)


def _render_bridge(added: list[str], removed: list[str], changed: list[str]) -> str:
    parts = [_NOTE_PREFIX]
    if added:
        parts.append(f"{_ADDED_HEAD} {', '.join(added)}")
    if removed:
        parts.append(f"{_REMOVED_HEAD} {', '.join(removed)}")
    if changed:
        parts.append(f"{_CHANGED_HEAD} {', '.join(changed)}")
    parts.append(_TRAILER + "]")
    return "\n".join(parts)


def _render_eager(
    agent: Any,
    added: list[str],
    removed: list[str],
    changed: list[str],
    defs_by_name: dict[str, Any],
) -> str:
    from tools.tool_search_catalog import compact_tool_signature

    parts = [_NOTE_PREFIX]
    budget = _signature_budget_chars(agent)
    used = 0

    def _section(head: str, names: list[str]) -> None:
        nonlocal used
        if not names:
            return
        parts.append(head)
        overflow_at = None
        for idx, name in enumerate(names):
            tool_def = defs_by_name.get(name)
            line = f"- {compact_tool_signature(tool_def)}" if tool_def is not None else f"- {name}"
            if used + len(line) + 1 > budget:
                overflow_at = idx
                break
            parts.append(line)
            used += len(line) + 1
        if overflow_at is not None:
            remaining = names[overflow_at:]
            parts.append(", ".join(remaining))
            parts.append(f"(+{len(remaining)} more{_OVERFLOW_HINT})")

    _section(_ADDED_HEAD_EAGER, added)
    if removed:
        parts.append(f"{_REMOVED_HEAD} {', '.join(removed)}")
    _section(_CHANGED_HEAD_EAGER, changed)
    parts.append(_TRAILER + "]")
    return "\n".join(parts)


def stage_tools_index_note(agent: Any, live_defs: Iterable[Any]) -> bool:
    """Stage a cumulative trailing note when the live registry changed under the frozen array.

    Returns whether a note was staged. The system prompt and ``agent.tools`` bytes are never
    mutated; the note rides the per-turn user-message channel via ``consume_mcp_tools_note``.
    """
    live_list = list(live_defs or [])
    stored = getattr(agent, "_window_tools_snapshot", None)
    if not isinstance(stored, dict):
        stored = {}
    current = snapshot_from_defs(live_list)
    hidden = set(getattr(agent, "_window_hidden_tools", None) or ()) | set(_hidden_names_from_config())
    agent._window_hidden_tools = frozenset(hidden)
    added, removed, changed = _diff(stored, current)
    added = [n for n in added if n not in hidden]
    changed = [n for n in changed if n not in hidden]
    agent._window_removed_tools = frozenset(removed)
    signature = (tuple(added), tuple(removed), tuple(changed))
    told = getattr(agent, "_mcp_tools_told", None)
    if told == signature or (told is None and not (added or removed or changed)):
        agent._mcp_tools_told = signature
        return False
    agent._mcp_tools_told = signature
    bridge_active = _bridge_active(agent)
    if not added and not removed and not changed:
        agent._mcp_tools_note = f"{_NOTE_PREFIX}{_ACCURATE_AGAIN}]"
        agent._window_added_tools = frozenset()
    elif bridge_active:
        agent._mcp_tools_note = _render_bridge(added, removed, changed)
        agent._window_added_tools = frozenset()
    else:
        defs_by_name = {_def_name(d): d for d in live_list if _def_name(d)}
        agent._mcp_tools_note = _render_eager(agent, added, removed, changed, defs_by_name)
        agent._window_added_tools = frozenset(added + changed)
    logger.info(
        "Session %s: tools changed inside the frozen window (+%d/-%d/~%d, bridge=%s); delivering the "
        "change as a turn note (prefix cache preserved).",
        getattr(agent, "session_id", None), len(added), len(removed), len(changed), bridge_active,
    )
    return True


def unavailable_in_window(agent: Any, name: str) -> bool:
    """True when *name* was in the frozen tools[] snapshot and left the live tool surface.

    Bridge tools (``tool_search``, ``tool_describe``, ``tool_call``) and non-registry tools
    (context-engine, authorized dynamic, or synthetic tools never backed by ``tools.registry``)
    are never flagged unavailable merely for being absent from ``tools.registry``.
    """
    if not name or not is_window_frozen(agent):
        return False
    snapshot = getattr(agent, "_window_tools_snapshot", None)
    if not isinstance(snapshot, dict) or name not in snapshot:
        return False
    try:
        from tools.tool_search_catalog import BRIDGE_TOOL_NAMES

        if name in BRIDGE_TOOL_NAMES:
            return False
    except Exception as exc:  # health: allow BLE001 -- bridge-name check is best-effort
        logger.debug("Bridge-name check failed in unavailable_in_window: %s", exc)
    if name in (getattr(agent, "_window_removed_tools", None) or ()):
        return True
    registry_backed = getattr(agent, "_window_registry_tools", None)
    if not registry_backed or name not in registry_backed:
        return False
    try:
        from tools.registry import registry

        return name not in set(registry.get_all_tool_names())
    except Exception:  # health: allow BLE001 -- registry probe only; an unreadable registry reports "available"
        return False
