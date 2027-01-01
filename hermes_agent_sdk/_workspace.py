"""Per-turn working-directory binding for SDK sessions."""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)


@contextmanager
def bind_workspace(cwd: str | None) -> Iterator[None]:
    """Pin *cwd* as the session workspace for the duration of one turn.

    Binds both the logical session cwd (``agent.runtime_cwd``) and the profile terminal scope's
    ``TERMINAL_CWD`` so relative paths in file/terminal tools resolve inside the workspace, and
    terminal commands start there. Without *cwd* the process cwd / launch environment stays in
    effect (the standalone-CLI behavior).
    """
    if not cwd:
        yield
        return
    from agent.runtime_cwd import reset_session_cwd, set_session_cwd
    from agent.runtime_scope import bind_terminal_policy
    from hermes_constants import get_hermes_home
    from tools.terminal_scope import build_profile_terminal_scope, reset_terminal_scope

    cwd_token = set_session_cwd(cwd)
    scope_token = None
    home = get_hermes_home()
    try:
        overlay = {k: v for k, v in os.environ.items() if k.startswith("TERMINAL_")}
        try:
            scope = build_profile_terminal_scope(home, env_overlay=overlay)
            scope["TERMINAL_CWD"] = cwd
            scope_token = bind_terminal_policy(scope, profile_home=home)
        except Exception:  # health: allow BLE001 -- a missing terminal policy must not abort a file-only turn
            logger.warning("hermes_agent_sdk: terminal scope unavailable for cwd=%s", cwd, exc_info=True)
        yield
    finally:
        if scope_token is not None:
            reset_terminal_scope(scope_token)
        reset_session_cwd(cwd_token)
