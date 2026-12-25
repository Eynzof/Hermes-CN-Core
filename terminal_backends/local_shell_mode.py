"""Per-call shell mode for the local backend (P-174).

``LocalEnvironment`` resolves one shell for its lifetime; a terminal call may ask
for the OTHER one (``terminal(shell="bash" | "pwsh")``).  This sibling owns that
decision so the environment module stays about process handling:

* :func:`effective_shell` — the ``(shell_type, shell_path)`` the command in flight
  must run under.  No override in scope → the environment's own shell.  An
  override resolves strictly (a host without Git Bash raises
  :class:`~terminal_backends.shell_modes.ShellModeUnavailable` for ``bash``; it
  never falls back to the other shell) and is cached per mode, so the second
  ``shell="bash"`` call reuses the same Git Bash binary.
* :func:`execute` — ``LocalEnvironment.execute``'s body: apply the override as a
  ContextVar scope, then run the fast-path ladder.  Both opt-in fast paths
  (persistent PowerShell session, ``cmd.exe``) are bound to the binary the
  environment started with, so an override runs through the spawn path.

``run_bounded_sync`` copies the calling thread's context into its deadline
worker, so the scope set here is visible to the spawn performed there.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from terminal_backends.environment import BaseEnvironment
from terminal_backends.shell_modes import (
    current_shell_mode,
    resolve_shell_for_mode,
    shell_mode_scope,
)

logger = logging.getLogger(__name__)


def effective_shell(env: Any) -> tuple[str, str]:
    """``(shell_type, shell_path)`` for the command being executed (see module doc)."""
    mode = current_shell_mode()
    if not mode or mode == getattr(env, "shell_mode", None):
        return getattr(env, "_shell_type", "bash"), getattr(env, "_shell_path", "")
    profiles = getattr(env, "_shell_profiles", None)
    if profiles is None:
        profiles = {}
        env._shell_profiles = profiles
    profile = profiles.get(mode)
    if profile is None:
        profile = resolve_shell_for_mode(mode)
        profiles[mode] = profile
    return profile


def effective_shell_type(env: Any) -> str:
    """The shell type (``bash`` / ``pwsh`` / ``powershell``) in effect now."""
    return effective_shell(env)[0]


def execute(
    env: Any,
    command: str,
    cwd: str = "",
    *,
    timeout: Optional[int] = None,
    stdin_data: Optional[str] = None,
    rewrite_compound_background: bool = True,
    bounded_capture: bool = False,
    yield_handler=None,
    allow_cwd_fallback: bool = False,
    output_callback=None,
    wait_for_pattern: Optional[str] = None,
    promote_on_timeout: bool = False,
    shell_mode: Optional[str] = None,
) -> dict:
    """``LocalEnvironment.execute``: apply *shell_mode*, then run the command."""
    kwargs = dict(
        timeout=timeout,
        stdin_data=stdin_data,
        rewrite_compound_background=rewrite_compound_background,
        bounded_capture=bounded_capture,
        yield_handler=yield_handler,
        allow_cwd_fallback=allow_cwd_fallback,
        output_callback=output_callback,
        wait_for_pattern=wait_for_pattern,
        promote_on_timeout=promote_on_timeout,
    )
    if shell_mode is None:
        return _execute_in_mode(env, command, cwd, **kwargs)
    # An unavailable mode raises on the first shell lookup, still on this thread
    # and before any spawn.
    with shell_mode_scope(shell_mode):
        return _execute_in_mode(env, command, cwd, **kwargs)


def _execute_in_mode(env: Any, command: str, cwd: str, **kwargs) -> dict:
    """The fast-path ladder, run under whatever shell mode is in scope."""
    if current_shell_mode() in (None, getattr(env, "shell_mode", None)):
        served = _fast_path(env, command, cwd, **kwargs)
        if served is not None:
            return served
    base_kwargs: dict[str, Any] = {
        "timeout": kwargs["timeout"],
        "stdin_data": kwargs["stdin_data"],
        "rewrite_compound_background": kwargs["rewrite_compound_background"],
        "bounded_capture": kwargs["bounded_capture"],
        "allow_cwd_fallback": kwargs["allow_cwd_fallback"],
    }
    if kwargs["yield_handler"] is not None:
        base_kwargs["yield_handler"] = kwargs["yield_handler"]
    if kwargs["output_callback"] is not None:
        base_kwargs["output_callback"] = kwargs["output_callback"]
    if kwargs["wait_for_pattern"]:
        base_kwargs["wait_for_pattern"] = kwargs["wait_for_pattern"]
    if kwargs["promote_on_timeout"]:
        base_kwargs["promote_on_timeout"] = True
    result = BaseEnvironment.execute(env, command, cwd, **base_kwargs)
    # [CN-fork P-037/P-052] surface PowerShell down-level / bash_fix rewrites once.
    pwsh_warnings = getattr(env, "_pwsh_warnings", None)
    if pwsh_warnings and isinstance(result, dict):
        result["pwsh_warnings"] = pwsh_warnings
    env._pwsh_warnings = None
    bash_fix_warnings = getattr(env, "_bash_fix_warnings", None)
    if bash_fix_warnings and isinstance(result, dict):
        result["bash_fix_warnings"] = bash_fix_warnings
    env._bash_fix_warnings = None
    return result


def _fast_path(
    env: Any,
    command: str,
    cwd: str,
    *,
    timeout,
    stdin_data,
    rewrite_compound_background,
    bounded_capture,
    yield_handler,
    allow_cwd_fallback,
    output_callback,
    wait_for_pattern,
    promote_on_timeout,
) -> Optional[dict]:
    """The opt-in PowerShell session / cmd.exe paths, or None to spawn.

    Each declines (returns None or raises :class:`_SessionFallback`) on anything it
    cannot serve; a bug inside one must never wedge the tool, so a broader failure
    is logged and the spawn path takes over.
    """
    from terminal_backends.local import (  # health: allow PLC0415 -- local.py imports this sibling at module top
        _SessionFallback,
        _cmd_fast_path_eligible,
    )

    del allow_cwd_fallback
    if (
        yield_handler is not None
        or stdin_data is not None
        or bounded_capture
        or output_callback is not None
        or wait_for_pattern
        or promote_on_timeout
    ):
        return None
    if effective_shell_type(env) not in ("powershell", "pwsh"):
        return None
    if env._pwsh_session_reuse:
        try:
            return env._execute_via_session(
                command,
                cwd,
                timeout=timeout,
                rewrite_compound_background=rewrite_compound_background,
            )
        except _SessionFallback as exc:
            logger.info("PowerShell session fast path declined (%s); using spawn.", exc)
        except Exception as exc:  # health: allow BLE001 -- spawn path is the safety net
            logger.warning(
                "PowerShell session execute failed (%s); using spawn.",
                exc,
                exc_info=True,
            )
    if env._cmd_fast_path and _cmd_fast_path_eligible(command):
        try:
            return env._execute_via_cmd(command, cwd, timeout=timeout)
        except _SessionFallback as exc:
            logger.info("cmd fast path declined (%s); using spawn.", exc)
        except Exception as exc:  # health: allow BLE001 -- spawn path is the safety net
            logger.warning(
                "cmd fast path failed (%s); using spawn.", exc, exc_info=True
            )
    return None
