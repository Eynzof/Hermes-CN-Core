"""Per-command MSYS argv path-conversion decision for native Windows tools.

Git Bash / MSYS2 rewrites arguments that look like POSIX paths (``/FO``, ``/c/x``,
``/d/repo/input dir``) into native ``C:/...`` spellings before a *native* Windows
program starts. That conversion is what makes a POSIX path held in a shell variable
reach Python/Node in a form they can open; it also corrupts single-slash switches of
native Windows tools (``tasklist /FO`` becomes ``C:/Program Files/Git/FO``).

The decision itself lives in :mod:`tools.environments.shell_compat.msys_policy` and
runs over the lossless shell IR (quoting, lists, pipelines, substitutions, nested
``bash -c`` scripts, wrapper unwrapping). This module is the ``local.py``-facing
entry point: it applies the decision to a child env (``MSYS_NO_PATHCONV=1`` /
``MSYS2_ARG_CONV_EXCL=*``) only for slash-flag native commands and clears those
variables for every other command, so conversion stays enabled there.
"""

from __future__ import annotations


def needs_msys_no_pathconv(command: str) -> bool:
    """True when *command* runs a native Windows tool whose switches use single-slash flags.

    Git Bash's MSYS argv path conversion rewrites an argument like ``/FO`` or ``/c``
    into ``C:/Program Files/Git/FO`` before a native Windows program sees it, breaking
    ``tasklist``, ``schtasks``, ``wmic``, ``cmd /c``, ``msiexec`` and friends.  For every
    OTHER command conversion stays ON, so a POSIX path in a shell variable reaches a
    native program (Python, Node, ...) in the native spelling it can open.

    Delegates to :func:`tools.environments.shell_compat.msys_policy.msys_path_conversion_disabled`;
    a malformed command keeps conversion ON.
    """
    if not command:
        return False
    try:
        from tools.environments.shell_compat.msys_policy import msys_path_conversion_disabled
        return msys_path_conversion_disabled(command)
    except Exception:  # health: allow BLE001 -- a malformed command keeps conversion ON
        return False


def apply_msys_pathconv_for_command(env: dict, command: str) -> None:
    """Set/clear the MSYS opt-out variables in *env* for one Windows command."""
    if command and needs_msys_no_pathconv(command):
        env["MSYS_NO_PATHCONV"] = "1"
        env["MSYS2_ARG_CONV_EXCL"] = "*"
    else:
        env.pop("MSYS_NO_PATHCONV", None)
        env.pop("MSYS2_ARG_CONV_EXCL", None)
