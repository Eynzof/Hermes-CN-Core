"""Coordinator-mode predicate (MiniMax-Code M6, analyze.md §M6.1).

Opt-in only (``agent.role: coordinator`` or the coordinator toolset active); solo remains the
default for tightly coupled single-session work. Kept in one tiny module so the delegation
dispatch, toolset resolver and coordinator review share the same answer.
"""
from __future__ import annotations

from typing import Any


def is_coordinator_agent(agent: Any) -> bool:
    """True when *agent* is a coordinator session (role attr, coordinator toolset, or config)."""
    if agent is None:
        return False
    role = getattr(agent, "role", None)
    if role is None:
        role = getattr(agent, "agent_role", None)
    if str(role or "").strip().lower() == "coordinator":
        return True
    enabled = getattr(agent, "enabled_toolsets", None) or ()
    try:
        if "coordinator" in enabled:
            return True
    except TypeError:
        pass
    try:
        from hermes_cli.config import load_config_readonly
        cfg_agent = (load_config_readonly() or {}).get("agent") or {}
        return str((cfg_agent or {}).get("role") or "").strip().lower() == "coordinator"
    except Exception:  # health: allow BLE001 -- config read only; solo is the safe default
        return False


__all__ = ["is_coordinator_agent"]
