"""Bash command preprocessing for Windows path compatibility.

The emitter lives in :mod:`tools.environments.shell_compat.unquoted` (the
lexer-driven, path-word-aware implementation shared with the compatibility
translator); this module keeps the historical entry points used by
:mod:`tools.environments.local` as thin delegates.
"""

from __future__ import annotations

import sys


def _process_unquoted(cmd: str) -> str:
    """Normalize unquoted Windows path words in *cmd* (see shell_compat.unquoted)."""
    from tools.environments.shell_compat.unquoted import _process_unquoted as _impl

    return _impl(cmd)


def _prepare_bash_cmd(cmd: str) -> str:
    r"""Prepare a command string for safe use with bash -c on Windows.

    On Windows, bash consumes backslashes as escape sequences outside of
    quotes; the shell-compat emitter rewrites only words its path oracle
    recognizes as Windows paths (``D:\repo\src``, ``\\server\share``, ...)
    while preserving POSIX escapes (``cat foo\bar`` is ``foobar`` to bash,
    not ``foo/bar``).  See ``shell_compat.unquoted`` for the full rules.

    On non-Windows platforms the command is returned unchanged.
    """
    if sys.platform != "win32":
        return cmd
    return _process_unquoted(cmd)
