"""Headless launch helpers for ``hermes_cli.main`` (``--no-skills`` propagation).

Kept in a topical sibling so the main facade stays within its file-size cap.
"""

from __future__ import annotations

import os
import sys


def no_skills_requested() -> bool:
    """--no-skills / HERMES_NO_SKILLS: skip bundled-skills sync for this launch."""
    raw = os.environ.get("HERMES_NO_SKILLS", "")  # health: allow HX002 -- transient per-launch CLI flag (--no-skills) propagated to the gateway child, not persistent config
    return raw.strip().lower() in ("1", "true", "yes", "on")


def apply_no_skills_env(args) -> None:
    """Export the transient no-skills marker for child processes of this launch."""
    if getattr(args, "no_skills", False):
        os.environ["HERMES_NO_SKILLS"] = "1"  # health: allow HX002 -- transient per-launch CLI flag (--no-skills) propagated to the gateway child, not persistent config


def run_oneshot_from_args(args) -> None:
    """Top-level --oneshot / -z: single-shot mode, stdout = final response only.

    Bypasses cli.py entirely; the transport launcher never returns.
    """
    apply_no_skills_env(args)
    from hermes_cli.gateway_chat_startup import launch_gateway_chat
    sys.exit(launch_gateway_chat(args))


__all__ = ["apply_no_skills_env", "no_skills_requested", "run_oneshot_from_args"]
