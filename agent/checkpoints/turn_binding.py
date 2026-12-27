"""Bind the current turn's first shadow-git checkpoint onto its user message ``display_metadata``.

Best-effort bookkeeping only: never raises and never blocks tool execution when
checkpoints are disabled, no persistent session/DB is active, or the session runs
on a container terminal backend.
"""
from __future__ import annotations

import logging
import math
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _valid_checkpoint_info(info: Any) -> Optional[dict[str, Any]]:
    if not isinstance(info, dict):
        return None
    commit_hash = info.get("hash")
    cwd = info.get("cwd")
    taken_at = info.get("taken_at")
    if not isinstance(commit_hash, str) or not commit_hash.strip():
        return None
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    if isinstance(taken_at, bool) or not isinstance(taken_at, (int, float)) or not math.isfinite(taken_at):
        return None
    return {"hash": commit_hash, "cwd": cwd, "taken_at": float(taken_at)}


def _current_turn_user_message(agent: Any, messages: Any = None) -> Optional[dict[str, Any]]:
    """Locate the current turn's live user message dict, or ``None`` if unavailable."""
    msg_list = messages if isinstance(messages, list) else getattr(agent, "_session_messages", None)
    if not isinstance(msg_list, list) or not msg_list:
        return None
    idx = getattr(agent, "_persist_user_message_idx", None)
    if isinstance(idx, int) and not isinstance(idx, bool):
        if idx < 0:
            return None
        if idx < len(msg_list):
            candidate = msg_list[idx]
            if isinstance(candidate, dict) and candidate.get("role") == "user":
                return candidate
        return None
    from session_rules.turns import user_originated_turn_view

    fallback: Optional[dict[str, Any]] = None
    for msg in reversed(msg_list):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        if user_originated_turn_view(msg) is not None:
            return msg
        if fallback is None:
            fallback = msg
    return fallback


def _persist_checkpoint_metadata(agent: Any, user_msg: dict[str, Any], checkpoint_meta: dict[str, Any]) -> None:
    """Merge ``{"checkpoint": ...}`` into the durable user row without altering content or ``api_content``."""
    if getattr(agent, "_persist_disabled", False):
        return
    session_id = getattr(agent, "session_id", None)
    session_db = getattr(agent, "_session_db", None)
    row_id = user_msg.get("_row_id")
    if not session_id or session_db is None or isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
        return
    row_session_id = user_msg.get("_submit_row_session_id") or session_id
    from agent.agent_init_session import agent_interface
    from agent.session_persistence import _persist_lock

    patch = {"checkpoint": checkpoint_meta}
    with _persist_lock(agent):
        store = agent_interface(agent)
        if store is not None:
            store.messages.merge_message_display_metadata(row_session_id, row_id, patch)
            return
        merger = getattr(session_db, "merge_message_display_metadata", None)
        if callable(merger):
            merger(row_session_id, row_id, patch)


def bind_turn_checkpoint(agent: Any, working_dir: str, messages: Any = None) -> bool:
    """Record the first checkpoint taken or reused in this turn onto the turn's user message.

    Returns ``True`` when metadata was bound to the current turn's user message, ``False`` otherwise.
    Never raises.
    """
    try:
        if getattr(agent, "_turn_checkpoint_bound", False):
            return False
        mgr = getattr(agent, "_checkpoint_mgr", None)
        if mgr is None or not getattr(mgr, "enabled", False):
            return False
        getter = getattr(mgr, "last_checkpoint_for", None)
        checkpoint_meta = _valid_checkpoint_info(getter(working_dir) if callable(getter) else None)
        if checkpoint_meta is None:
            return False
        user_msg = _current_turn_user_message(agent, messages)
        if user_msg is None:
            return False
        existing = user_msg.get("display_metadata")
        if isinstance(existing, dict) and existing.get("checkpoint"):
            agent._turn_checkpoint_bound = True
            return False
        from agent.message_metadata import _set_display_metadata_key

        _set_display_metadata_key(user_msg, "checkpoint", checkpoint_meta)
        agent._turn_checkpoint_bound = True
        _persist_checkpoint_metadata(agent, user_msg, checkpoint_meta)
        return True
    except Exception:
        logger.debug("turn checkpoint display_metadata binding skipped", exc_info=True)
        return False


def ensure_terminal_checkpoint(agent: Any, function_args: dict[str, Any], effective_task_id: str) -> None:
    """Take and bind a host checkpoint before a destructive terminal command."""
    from terminal_backends.workspace_paths import container_backend_for_task

    if container_backend_for_task(effective_task_id or "default") is not None:
        return
    from agent.runtime_cwd import scope_terminal_cwd

    command = function_args.get("command", "")
    cwd = function_args.get("workdir") or scope_terminal_cwd() or os.getcwd()
    agent._checkpoint_mgr.ensure_checkpoint(cwd, f"before terminal: {command[:60]}")
    bind_turn_checkpoint(agent, cwd)
