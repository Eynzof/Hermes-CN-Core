"""The ``terminal`` tool's description and JSON schema (the facade's contract: re-exported by
``tools.terminal_tool`` so ``tools.terminal_tool.TERMINAL_SCHEMA`` stays the import target)."""

from __future__ import annotations

import logging
import os
from typing import Any

from tools.terminal_tool_shell_mode import SHELL_PROPERTY

logger = logging.getLogger(__name__)


def _safe_parse_import_env(name: str, default: Any, converter, type_label: str):
    """Parse a module-level numeric env var; a malformed value must never make
    the module unloadable at import time (CLI, ACP, tests, tool discovery)."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return converter(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid value for %s: %r (expected %s). Falling back to %r.",
            name, raw, type_label, default,
        )
        return default


# Hard cap on foreground timeout; override via TERMINAL_MAX_FOREGROUND_TIMEOUT env var.
FOREGROUND_MAX_TIMEOUT = _safe_parse_import_env("TERMINAL_MAX_FOREGROUND_TIMEOUT", 600, int, "integer")

# Tool description for LLM
# [CN-fork] P-058: the first sentence is the anchor ``_build_dynamic_terminal_description``
# rewrites to the shell the terminal actually runs (git-bash / pwsh / powershell); upstream's
# "stated in your environment section" sentence is kept verbatim behind it. The pager hint is
# the second anchor (PowerShell gets "Out-Host -Paging").
TERMINAL_TOOL_DESCRIPTION = """Execute shell commands. The host OS, shell, and terminal backend are stated in your environment section — write for THAT platform. Each command starts from a clean env (pass env vars inline: FOO=1 cmd). Prefer workdir= over stateful cd (bare cd persists — watch cwd_changed).

Do NOT use cat/head/tail (use read_file), grep/rg/find/ls (use search_files), sed/awk (use patch), or echo/heredoc file creation (use write_file). Output auto-truncates to a file — never pipe through tail/head; prefer quiet flags (pytest -q, mvn.cmd -B -q). Pipe git output to cat if it might page.
Foreground returns when done — set timeout generously; never background a sleep. Background outlives the call. pty/notify/heartbeat/persist_on_release need background=true.
"""

TERMINAL_SCHEMA = {
    "name": "terminal",
    "description": TERMINAL_TOOL_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Command to run (optional for mode='interactive')."
            },
            # --- [CN-fork] P-073: per-call shell mode (local backend) ---
            "shell": SHELL_PROPERTY,
            # --- [CN-fork] P-061: mode / interactive / session continuation ---
            "mode": {
                "type": "string",
                "enum": ["run", "execute", "foreground", "background", "interactive"],
                "description": "foreground (default) | background | interactive."
            },
            "interactive": {
                "type": "boolean",
                "description": "Interactive shell/REPL (local PTY); same as mode='interactive'.",
                "default": False
            },
            "process_id": {
                "type": "string",
                "description": "Continue background session (session_id): send `command`, wait for new output."
            },
            "background": {
                "type": "boolean",
                "description": "Keep running after this call returns; returns session_id.",
                "default": False
            },
            "timeout": {
                "type": "integer",
                "description": f"Seconds (default 180; max {FOREGROUND_MAX_TIMEOUT}; beyond it runs in background).",
                "minimum": 1
            },
            "workdir": {
                "type": "string",
                "description": "Working directory for this command."
            },
            # --- [CN-fork] P-061: foreground timeout / pattern promotion ---
            "promote_on_timeout": {
                "type": "boolean",
                "description": "Foreground: keep running past timeout, return a background session_id.",
                "default": False
            },
            "wait_for_pattern": {
                "type": "string",
                "description": "Regex: return early when matched (promote_on_timeout) or wait for it (process_id)."
            },
            "inactivity_timeout": {
                "type": "integer",
                "description": "Silence seconds before a process_id wait returns early.",
                "minimum": 1
            },
            "pty": {
                "type": "boolean",
                "description": "With background=true: pseudo-terminal for interactive CLIs.",
                "default": False
            },
            "notify": {
                "description": "With background=true: true on exit; ['pattern'] on matching line.",
                "anyOf": [
                    {"type": "boolean"},
                    {"type": "array", "items": {"type": "string"}}
                ]
            },
            "heartbeat": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "With background=true: notify every N seconds (min 60); implies notify=true."
            },
            "persist_on_release": {
                "type": "boolean",
                "default": False,
                "description": "With background=true: survive session end (not host exit)."
            }
            # Legacy aliases (unadvertised, still accepted): notify_on_complete
            # (bool) and watch_patterns (list). notify=true|[...] maps onto
            # them in the dispatch wrapper; explicit notify wins on conflict.
        },
        "required": ["command"]
    }
}
