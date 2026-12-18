"""[CN-fork] P-016/P-019, P-131: the Windows shell a background command runs under.

``ProcessRegistry`` asks two things of it: the PowerShell argv when the session's shell is
PowerShell (P-016/P-019), and the command text Git Bash should run (P-131). Kept beside the
registry, which is about process lifecycles, not shell spellings.
"""

from __future__ import annotations

import platform
from typing import Optional

from terminal_backends.bash_fix import fix_bash_command
from terminal_backends.local import _build_powershell_background_script, _resolve_shell, _with_msystem_neutralized

_IS_WINDOWS = platform.system() == "Windows"


def _windows_powershell_bg_argv(command: str, cwd: str) -> Optional[list]:
    """[CN-fork P-016/P-019] On Windows without a usable Git Bash (or with
    HERMES_SHELL_TYPE=pwsh/powershell) background commands run under the same
    PowerShell the foreground terminal uses; None everywhere else."""
    if not _IS_WINDOWS:
        return None
    shell_type, shell_path = _resolve_shell()
    if shell_type not in ("pwsh", "powershell"):
        return None
    script = _build_powershell_background_script(command=command, cwd=cwd, shell_type=shell_type)
    return [shell_path, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script]


def _git_bash_background_command(command: str) -> str:
    """[CN-fork] P-131: on Windows a background command run by Git Bash gets the rewrite a
    foreground one gets in ``LocalEnvironment._wrap_command`` (P-052): bash_fix, then
    ``MSYSTEM`` neutralized. Without it ``echo x > C:\\Users\\me\\out`` run with
    ``background=true`` wrote a file literally named ``C:Usersmeout`` and reported success
    (dev-fix 468dee0f4a1). PowerShell is left alone: ``_windows_powershell_bg_argv``
    builds from ``session.command``, and ``_find_shell`` would raise with no Git Bash."""
    shell_type, bash_path = _resolve_shell()
    if shell_type != "bash":
        return command
    return _with_msystem_neutralized(fix_bash_command(command).command, bash_path)
