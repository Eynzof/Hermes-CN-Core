"""Checkpoint-enablement resolution for TUI-created agents (issue #79625).

Desktop sessions (``hermes serve`` → TUI gateway) never set ``HERMES_TUI_CHECKPOINTS``
(that env var is only set by the ``hermes --tui --checkpoints`` CLI path), so agent
creation previously gated filesystem checkpointing on the env var alone and silently
ignored ``checkpoints.enabled`` in config.yaml. These helpers resolve enablement the
way the messaging gateway does (``gateway/run.py`` ``_checkpoint_agent_kwargs``):
the env var (explicit CLI opt-in) wins when set, otherwise the ``checkpoints``
config section applies with ``DEFAULT_CONFIG`` defaults.
"""

import logging
import os

from utils import is_truthy_value

logger = logging.getLogger(__name__)


def _load_checkpoints_enabled(cfg: dict | None = None) -> bool:
    """Whether filesystem checkpoints are enabled for TUI-created agents.

    Keeps the legacy ``checkpoints: true`` bool form working and falls back to the
    ``DEFAULT_CONFIG`` default when the section is absent or malformed.
    """
    cp_cfg = (cfg or {}).get("checkpoints", {})
    if isinstance(cp_cfg, bool):
        cp_cfg = {"enabled": cp_cfg}
    elif not isinstance(cp_cfg, dict):
        cp_cfg = {}
    from hermes_cli.config import DEFAULT_CONFIG
    return bool(cp_cfg.get("enabled", DEFAULT_CONFIG["checkpoints"]["enabled"]))


def resolve_checkpoints_enabled(cfg: dict | None = None) -> bool:
    """Resolve checkpoint enablement with the env-var override first.

    ``HERMES_TUI_CHECKPOINTS`` (set by ``hermes --tui --checkpoints``) is the
    explicit opt-in and wins when present; otherwise fall back to the
    ``checkpoints`` config section (issue #79625 — the desktop backend never
    sets the env var, so config was being silently ignored).
    """
    env_val = os.environ.get("HERMES_TUI_CHECKPOINTS")
    if env_val is not None:
        return is_truthy_value(env_val)
    return _load_checkpoints_enabled(cfg)


def _resolve_checkpoint_hash(mgr, cwd: str, ref: str) -> str:
    """``/rollback`` number or hash → the checkpoint's hash (``agent/checkpoints/refs.py``, every surface's rule)."""
    from agent.checkpoints.refs import resolve_checkpoint_ref
    return resolve_checkpoint_ref(mgr.list_checkpoints(cwd), ref)



def undo_rollback_hint_for(session: dict, target_message: dict, kept_history: list) -> dict | None:
    """``/undo``'s changed-files line for a sidecar session (``agent/checkpoints/undo_hint.py``): the same
    manager, cwd and container refusal its ``rollback.*`` methods use. None: no line.

    The store is the SESSION's profile's (``_resolve_checkpoint_base`` reads the bound HERMES_HOME), so the
    whole read runs under that profile's runtime scope: an RPC thread otherwise holds the launch profile's."""
    mgr = getattr(session.get("agent"), "_checkpoint_mgr", None)
    if mgr is None or not mgr.enabled:
        return None
    from agent.checkpoints.undo_hint import undo_hint_payload, undo_span_start
    from tui_gateway import server  # method bodies are bound onto server.py's globals (method_ctx.py)

    def hint(mgr, cwd):  # under the same profile scope rollback.restore runs in (_with_checkpoints)
        if server._container_checkpoint_refusal(session, mgr, cwd):  # ty: ignore[missing-attribute]
            return None
        since = undo_span_start((target_message or {}).get("timestamp"), kept_history)
        return undo_hint_payload(mgr, cwd, since, task_id=None)
    return server._with_checkpoints(session, hint)


def undo_hint_fields(session: dict, rewound, params: dict) -> dict:
    """``session.undo``'s ``undo_hint`` field for a rewind ``(kept, live_view, count)``; ``{}`` for none or /retry."""
    if not rewound or not rewound[2] or params.get("intent") == "retry":
        return {}
    hint = undo_rollback_hint_for(session, rewound[1], rewound[0])
    return {"undo_hint": hint} if hint else {}


def validate_rollback_list_params(params: dict) -> dict | None:
    """Validate optional ``undo_since`` and ``undo_message_id`` on ``rollback.list``; None when valid."""
    from agent.checkpoints.undo_hint import parse_undo_since_param

    if params.get("undo_since") is not None:
        valid_since, _ = parse_undo_since_param(params["undo_since"])
        if not valid_since:
            return {
                "reason": "invalid_params",
                "field": "undo_since",
                "detail": "must be a Unix timestamp or ISO-8601 string",
            }
    if params.get("undo_message_id") is not None and type(params["undo_message_id"]) is not int:
        return {
            "reason": "invalid_params",
            "field": "undo_message_id",
            "detail": "must be an integer",
        }
    return None


def _session_rows_for_undo_list(session: dict, cut: int, *, need_target: bool) -> list[dict]:
    """Read durable conversation rows (with ``_row_id``) for ``undo_message_id``, falling back to live history."""
    from tui_gateway import server

    rows: list[dict] = []
    row_session = server._submit_row_target_key(session)  # ty: ignore[missing-attribute]
    if row_session:
        from persistence.conversation.messages import ConversationRequest

        with server._session_db(session) as db, server._persistence_for(db) as persistence:  # ty: ignore[missing-attribute]
            if persistence is not None:
                try:
                    rows = [
                        m.as_openai_message()
                        for m in persistence.messages.read_conversation(
                            row_session, ConversationRequest(include_lineage=True, include_row_ids=True)
                        )
                    ]
                    if need_target and not any(m.get("_row_id") == cut for m in rows):
                        found = persistence.messages.read_display_message(row_session, cut, include_lineage=True)
                        if found is not None:
                            rows.append({"_row_id": int(found.id), "timestamp": found.timestamp, "role": found.role})
                except Exception:
                    logger.debug("rollback.list DB history lookup failed; falling back to live history", exc_info=True)
    if rows:
        return rows
    lock = session.get("history_lock")
    if lock is not None:
        with lock:
            return list(session.get("history") or ())
    return list(session.get("history") or ())


def undo_hint_for_rollback_list(session: dict, mgr, cwd: str, params: dict) -> dict | None:
    """Compute ``rollback.list``'s ``undo_hint`` under the caller's already-bound profile scope."""
    undo_since = params.get("undo_since")
    undo_message_id = params.get("undo_message_id")
    if undo_since is None and undo_message_id is None:
        return None
    from agent.checkpoints.undo_hint import resolve_undo_list_span, undo_hint_payload
    from tui_gateway import server

    if server._container_checkpoint_refusal(session, mgr, cwd):  # ty: ignore[missing-attribute]
        return None
    rows = (
        _session_rows_for_undo_list(session, undo_message_id, need_target=undo_since is None)
        if undo_message_id is not None
        else ()
    )
    since = resolve_undo_list_span(undo_since, undo_message_id, rows)
    return undo_hint_payload(mgr, cwd, since, task_id=None) if since is not None else None
