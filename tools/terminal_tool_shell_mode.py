"""Shell-mode surface of the terminal tool (P-174 / P-175).

The terminal tool offers two shell modes and runs them through
:mod:`terminal_backends.shell_modes`.  This sibling owns everything that turns
that availability into the model-facing surface:

* :func:`detect_shell_for_description` — the shell an UNDECIDED command runs (the
  configured mode when the host can run it, else git-bash → pwsh → 5.1).  With both
  shells runnable it is only the fallback: ``auto`` reads each command first (P-175).
* :func:`build_dynamic_description` — the schema override registered as the
  terminal tool's ``dynamic_schema_overrides``: the platform sentence, the mode
  summary, and a ``shell`` enum narrowed to the modes this host can actually run.
* :func:`resolve_shell_mode` — validation of the ``shell=`` argument: unknown
  spelling, a mode the host cannot run, or a non-local backend are all refused
  with an actionable error instead of quietly running the other shell.  ``auto``
  (or no argument at all) is not an error and not a fixed mode: on a host that runs
  both shells it is resolved from the command itself
  (:func:`terminal_backends.shell_modes.resolve_auto_shell`), and only that case
  earns a mention in the result (:func:`shell_result_fields`).
* :func:`interactive_shell_command` — the REPL a bare ``mode="interactive"`` call
  starts, in the mode the call asked for.

The terminal tool keeps the thin call sites and re-exports these names, so
``tools.terminal_tool.<name>`` stays the import/patch target (the facade's
long-standing contract for its ``terminal_tool_*`` companions).
"""

from __future__ import annotations

import copy
import json
import logging
import sys
from dataclasses import dataclass
from typing import Any, Optional

from terminal_backends.shell_modes import (
    MODE_AUTO,
    MODES,
    SCHEMA_MODES,
    ShellModeUnavailable,
    available_modes,
    default_mode,
    default_probes,
    describe_modes,
    normalize_mode,
    resolve_auto_shell,
    resolve_shell_for_mode,
    unavailability_reason,
)
from tools.registry import tool_error

logger = logging.getLogger(__name__)

#: Leading sentence in ``TERMINAL_TOOL_DESCRIPTION`` replaced per host shape.
_DESCRIPTION_LEAD = "Run shell commands on the OS/shell/backend named in your environment section."


@dataclass(frozen=True)
class ShellChoice:
    """What one call's ``shell`` argument resolved to, and what the result says about it.

    ``mode`` is the mode to run (``None`` → the environment's own shell, which is what a
    non-local backend always gets).  ``shell_type`` names the binary family that will
    answer — ``pwsh`` and ``powershell`` are different binaries, and only the caller's
    report distinguishes them.  ``notice`` is the P-175 rule in one field: report the
    shell back only when ``auto`` had two shells to choose between, because a one-shell
    host has no choice to explain.
    """

    mode: Optional[str] = None
    shell_type: Optional[str] = None
    auto: bool = False
    detected: bool = False
    notice: bool = False

    def plan_fields(self) -> dict[str, Optional[str]]:
        """The ``_ExecPlan`` fields this choice contributes (see ``_plan_execution``)."""
        return {
            "shell_mode": self.mode,
            "shell_notice": self.shell_type if self.notice else None,
        }


def shell_result_fields(plan: Any) -> dict[str, str]:
    """Result metadata naming the shell ``auto`` ran (empty unless this host has both).

    A command run under ``shell="auto"`` may have gone to bash or to PowerShell and the
    model cannot tell from the output alone, so the result carries
    ``{"shell": "<what ran>", "shell_mode": "auto"}``.  On a host with one shell, and for
    an explicitly requested mode, this returns nothing: there the schema already said
    which shell it would be, and restating it on every call is noise.
    """
    notice = getattr(plan, "shell_notice", None)
    return {"shell": notice, "shell_mode": MODE_AUTO} if notice else {}


def shell_execute_kwargs(plan: Any, env_type: str) -> dict[str, str]:
    """Per-call ``shell_mode`` kwarg for ``LocalEnvironment.execute``, or ``{}``."""
    mode = getattr(plan, "shell_mode", None)
    return {"shell_mode": mode} if env_type == "local" and mode else {}


def merge_shell_result_fields(result_json: str, plan: Any) -> str:
    """Attach :func:`shell_result_fields` to a non-error JSON tool result."""
    fields = shell_result_fields(plan)
    if not fields:
        return result_json
    try:
        data = json.loads(result_json)
    except (TypeError, ValueError):
        return result_json
    if not isinstance(data, dict) or data.get("error"):
        return result_json
    data.update(fields)
    return json.dumps(data, ensure_ascii=False)


def shell_probes():
    """The real shell probe set (importable seam for tests)."""
    return default_probes()


def detect_shell_for_description(probes=None) -> str:
    """The shell type (``bash`` / ``pwsh`` / ``powershell``) an UNDECIDED command runs.

    Resolution lives in :mod:`terminal_backends.shell_modes` — one source of truth
    shared with the call validator and ``LocalEnvironment``, so the description can
    no longer promise a shell the terminal will not run.
    """
    mode = default_mode(probes)
    try:
        shell_type, _ = resolve_shell_for_mode(mode, probes)
    except Exception:  # health: allow BLE001 -- a schema override must never break registration
        return "bash" if mode == "bash" else "powershell"
    return shell_type


def build_dynamic_description(probes=None) -> Optional[dict]:
    """Schema overrides for the terminal tool: description + ``shell`` enum.

    For non-local backends (when *probes* is not injected), returns ``None`` so the
    static description stays untouched.
    """
    from tools.terminal_tool import (  # health: allow PLC0415 -- terminal_tool.py imports this sibling at module top
        TERMINAL_SCHEMA,
        TERMINAL_TOOL_DESCRIPTION,
        _get_env_config,
    )

    if probes is None:
        try:
            if _get_env_config().get("env_type", "local") != "local":
                return None
        except Exception as exc:  # health: allow BLE001 -- fall through to local description on config error
            logger.debug("Falling back to local terminal description: %s", exc)
    probes = probes or shell_probes()
    shell_type = detect_shell_for_description(probes)
    available = available_modes(probes)

    if len(available) > 1:
        platform_env = (
            "Run shell commands in bash (Git Bash / MSYS) or PowerShell on Windows — "
            '`shell="auto"` (the default) picks one per command.'
            if probes.is_windows
            else "Run shell commands in bash or PowerShell — "
            '`shell="auto"` (the default) picks one per command.'
        )
    elif shell_type == "pwsh":
        platform_env = (
            "Run PowerShell commands in a PowerShell 7 (pwsh) environment on Windows."
            if probes.is_windows
            else "Run PowerShell commands in a PowerShell 7 (pwsh) environment."
        )
    elif shell_type == "powershell":
        platform_env = (
            "Run PowerShell commands on a Windows PowerShell environment "
            "(PS7-only operators &&, ||, ??, ?. are down-levelled automatically when possible)."
        )
    elif probes.is_windows:
        platform_env = "Run shell commands in a bash (Git Bash / MSYS) environment on Windows."
    else:
        platform_env = _DESCRIPTION_LEAD

    mode_summary = describe_modes(probes)
    if _DESCRIPTION_LEAD in TERMINAL_TOOL_DESCRIPTION:
        description = TERMINAL_TOOL_DESCRIPTION.replace(
            _DESCRIPTION_LEAD, f"{platform_env} {mode_summary}", 1
        )
    else:
        description = f"{platform_env} {mode_summary} {TERMINAL_TOOL_DESCRIPTION}"

    raw_params: Any = TERMINAL_SCHEMA["parameters"]
    parameters: dict[str, Any] = copy.deepcopy(raw_params)
    _narrow_shell_enum(parameters["properties"]["shell"], available)
    return {"description": description, "parameters": parameters}


def _narrow_shell_enum(shell_spec: dict, available) -> None:
    """Restrict the schema's ``shell`` enum to ``auto`` plus the modes this host can run.

    ``auto`` is always offered: it can never be unavailable, because on a one-shell host
    it *is* that shell (P-175).  A model that copies a disabled mode out of an old
    transcript hits the error path, but the schema stops advertising it in the first place.
    """
    runnable = [mode for mode in MODES if mode in available] or list(MODES)
    shell_spec["enum"] = [MODE_AUTO, *runnable]
    missing = [mode for mode in MODES if mode not in available]
    if not missing:
        return
    shell_spec["description"] = (
        f"Shell: 'auto' runs {runnable[0]}; "
        f"{' and '.join(missing)} disabled (nothing detected, asking errors). "
        f"Available: {', '.join(shell_spec['enum'])}."
    )


def resolve_shell_mode(
    shell: Optional[str], env_type: str, command: object = None
) -> ShellChoice:
    """Validate a per-call ``shell=`` and resolve ``auto`` from *command*.

    ``None``, a blank string and ``"auto"`` all mean the same thing: let this module
    pick.  On a one-shell host that is trivially that shell; on a two-shell host it is
    the command's own syntax (:func:`terminal_backends.shell_modes.resolve_auto_shell`),
    which is the whole point of ``auto`` being the default (P-175).  An EXPLICIT mode
    stays strict — a mode this host cannot run is an error, never a silent switch.
    """
    from tools.terminal_tool import _Rejected  # health: allow PLC0415 -- terminal_tool.py imports this sibling at module top

    try:
        mode = normalize_mode(shell)
    except ValueError as exc:
        raise _Rejected(tool_error(str(exc))) from exc
    if env_type != "local":
        if mode != MODE_AUTO:
            raise _Rejected(
                tool_error(
                    f"shell='{mode}' applies to the local terminal backend only; this session "
                    f"runs commands in the '{env_type}' sandbox, whose shell is fixed by that "
                    "environment. Drop the `shell` argument (or switch terminal.backend to "
                    "local) to run the command."
                )
            )
        # The sandbox owns its shell: there is no host shell to choose and nothing to report.
        return ShellChoice(None, None, auto=True)
    if mode == MODE_AUTO:
        resolution = resolve_auto_shell(command)
        return ShellChoice(
            resolution.mode,
            resolution.shell_type,
            auto=True,
            detected=resolution.detected,
            notice=resolution.dual,
        )
    try:
        shell_type, _ = resolve_shell_for_mode(mode)
    except ShellModeUnavailable:
        reason = unavailability_reason(mode) or "the shell could not be started"
        raise _Rejected(
            _shell_unavailable_error(mode, reason, available_modes())
        ) from None
    return ShellChoice(mode, shell_type)


def _shell_unavailable_error(mode: str, reason: str, available) -> str:
    """The envelope for "this host cannot run that shell mode".

    Names the missing shell, why, and every way forward — install it, or use one of
    the modes that DO work.  A silent switch to another shell is not an option: the
    command in hand is written for the mode the caller asked for.
    """
    install = (
        "Install Git for Windows (git-bash) to enable bash mode"
        if mode == "bash"
        else "Install PowerShell 7 (pwsh) to enable PowerShell mode"
    )
    choices = ", ".join(f'"{m}"' for m in available)
    retry = f' (e.g. shell="{available[0]}")' if available else ""
    return tool_error(
        f"Shell mode '{mode}' is not available on this host: {reason}. "
        f"{install}, or retry with an available mode{retry}: {choices or 'none'}. "
        "The command was not run — it is written for the shell you asked for."
    )


def interactive_shell_command(shell_mode: Optional[str] = None) -> str:
    """The REPL command for a bare ``mode="interactive"`` call, in *shell_mode*.

    [CN-fork P-174] the mode the call asked for picks the REPL, so an interactive
    bash session is Git Bash even when the environment resolved PowerShell.
    """
    shell_type = "bash"
    if shell_mode:
        try:
            shell_type, _ = resolve_shell_for_mode(shell_mode)
        except Exception:  # health: allow BLE001 -- an interactive call must still get a REPL
            shell_type = "powershell"
    elif sys.platform == "win32":
        try:
            from terminal_backends.local import _resolve_shell  # health: allow PLC0415 -- defer local backend import until interactive call

            shell_type, _ = _resolve_shell()
        except Exception:  # health: allow BLE001 -- an interactive call must still get a REPL
            shell_type = "powershell"
    if shell_type == "bash":
        return "bash -i"
    if shell_type == "pwsh":
        return "pwsh -NoLogo -NoExit"
    return "powershell -NoLogo -NoExit"


#: The schema property advertised for ``shell``; the enum is narrowed per host.
SHELL_PROPERTY = {
    "type": "string",
    "enum": list(SCHEMA_MODES),
    "default": MODE_AUTO,
    "description": (
        "Shell for THIS command: 'auto' (default) picks from syntax when both run; "
        "'bash'/'pwsh' force one; unavailable errors."
    ),
}
