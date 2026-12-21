"""Compaction-window tools[] freeze and cumulative MCP/registry delta notices.

The assembled ``tools[]`` array heads every request, so any moved byte re-prefills the whole
conversation prefix.  Once the first response of a compaction window has been accepted the
array is frozen: registry changes (an MCP server connecting/disconnecting, a tool schema edit, a
plugin going live) never rewrite ``agent.tools`` mid-window.  Instead
:func:`stage_tools_index_note` compares the frozen snapshot with the live definition list and
stages one cumulative trailing user-message note behind the cached prefix, mirroring
``agent/skills_index_delta.py``.  Unfreezing happens only at a compaction boundary, an explicit
``/reload-mcp``, a model switch, or a PTC-mode switch (``invalidate_system_prompt`` clears the
window state; the next answered turn freezes a fresh snapshot).
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Iterable

logger = logging.getLogger("run_agent")

_NOTE_PREFIX = "[System: The available tools changed after this compaction window's tools[] was frozen."
_ADDED_HEAD = "Newly available (search for them with tool_search, then call via tool_call):"
_REMOVED_HEAD = 'No longer available (calls return an "unavailable" error):'
_CHANGED_HEAD = "Schema changed (retrieve the current schema with tool_describe):"
_ACCURATE_AGAIN = " The tools listed in this conversation's tool array are accurate again; earlier tool-change notes are superseded."
_TRAILER = "The tools listed above are the complete difference between your tool list and the live registry."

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
        from hermes_cli.config import load_config
        tools_cfg = (load_config() or {}).get("tools")
        raw = tools_cfg.get("freeze_per_compaction_window", True) if isinstance(tools_cfg, dict) else True
    except Exception:  # health: allow BLE001 -- an unreadable config keeps the freeze on (the safe default)
        return True
    if isinstance(raw, str):
        return raw.strip().lower() not in _FALSE_STRINGS
    return bool(raw)


def is_window_frozen(agent: Any) -> bool:
    return bool(getattr(agent, "_window_tools_frozen", False))


def freeze_window_tools(agent: Any) -> bool:
    """Capture the tools[] snapshot for a compaction window (idempotent; no-op when disabled)."""
    if is_window_frozen(agent):
        return False
    if not freeze_per_compaction_window_enabled():
        return False
    agent._window_tools_frozen = True
    agent._window_tools_snapshot = snapshot_from_defs(getattr(agent, "tools", None) or [])
    if not isinstance(getattr(agent, "_mcp_tools_told", None), tuple):
        agent._mcp_tools_told = None
    if not isinstance(getattr(agent, "_mcp_tools_note", None), str):
        agent._mcp_tools_note = None
    return True


def unfreeze_window_tools(agent: Any) -> None:
    """Forget the frozen tools[] snapshot (compaction boundary, reload, model/PTC switch)."""
    agent._window_tools_frozen = False
    agent._window_tools_snapshot = {}
    agent._mcp_tools_note = None
    agent._mcp_tools_told = None


def _diff(stored: dict[str, str], current: dict[str, str]) -> tuple[list[str], list[str], list[str]]:
    stored_names, current_names = set(stored), set(current)
    added = sorted(current_names - stored_names)
    removed = sorted(stored_names - current_names)
    changed = sorted(n for n in stored_names & current_names if stored[n] != current[n])
    return added, removed, changed


def _render(added: list[str], removed: list[str], changed: list[str]) -> str:
    if not added and not removed and not changed:
        return f"{_NOTE_PREFIX}{_ACCURATE_AGAIN}]"
    parts = [_NOTE_PREFIX]
    if added:
        parts.append(f"{_ADDED_HEAD} {', '.join(added)}")
    if removed:
        parts.append(f"{_REMOVED_HEAD} {', '.join(removed)}")
    if changed:
        parts.append(f"{_CHANGED_HEAD} {', '.join(changed)}")
    parts.append(_TRAILER + "]")
    return "\n".join(parts)


def stage_tools_index_note(agent: Any, live_defs: Iterable[Any]) -> bool:
    """Stage a cumulative trailing note when the live registry changed under the frozen array.

    Returns whether a note was staged.  The system prompt and ``agent.tools`` bytes are never
    mutated; the note rides the per-turn user-message channel via ``consume_mcp_tools_note``.
    """
    stored = getattr(agent, "_window_tools_snapshot", None)
    if not isinstance(stored, dict):
        stored = {}
    current = snapshot_from_defs(live_defs)
    added, removed, changed = _diff(stored, current)
    signature = (tuple(added), tuple(removed), tuple(changed))
    told = getattr(agent, "_mcp_tools_told", None)
    if told == signature or (told is None and not (added or removed or changed)):
        agent._mcp_tools_told = signature
        return False
    agent._mcp_tools_told = signature
    agent._mcp_tools_note = _render(added, removed, changed)
    logger.info(
        "Session %s: tools changed inside the frozen window (+%d/-%d/~%d); delivering the "
        "change as a turn note (prefix cache preserved).",
        getattr(agent, "session_id", None), len(added), len(removed), len(changed),
    )
    return True


def unavailable_in_window(agent: Any, name: str) -> bool:
    """True when *name* was in the frozen tools[] snapshot but the live registry dropped it."""
    if not name or not is_window_frozen(agent):
        return False
    snapshot = getattr(agent, "_window_tools_snapshot", None)
    if not isinstance(snapshot, dict) or name not in snapshot:
        return False
    try:
        from tools.registry import registry
        return name not in set(registry.get_all_tool_names())
    except Exception:  # health: allow BLE001 -- registry probe only; an unreadable registry reports "available"
        return False
