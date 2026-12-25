"""Coordinator-mode predicate (CN fork P-180, ported from PR #286 P-079).

Opt-in only (``agent.role: coordinator``, ``agent.coordinator_mode: true``, or the coordinator
toolset active); solo remains the default for single-session work. Kept in one tiny module so
delegation reporting and coordinator helpers share the same answer.
"""
from __future__ import annotations

from typing import Any

from utils import is_truthy_value


def is_coordinator_agent(agent: Any) -> bool:
    """True when *agent* is a coordinator session (role/flag attr, coordinator toolset, or config)."""
    if agent is None:
        return False
    role = getattr(agent, "role", None)
    if role is None:
        role = getattr(agent, "agent_role", None)
    if str(role or "").strip().lower() == "coordinator":
        return True
    if is_truthy_value(getattr(agent, "coordinator_mode", False), default=False):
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
        if not isinstance(cfg_agent, dict):
            return False
        if str(cfg_agent.get("role") or "").strip().lower() == "coordinator":
            return True
        return is_truthy_value(cfg_agent.get("coordinator_mode", False), default=False)
    except Exception:  # health: allow BLE001 -- config read only; solo is the safe default
        return False


__all__ = ["is_coordinator_agent"]
