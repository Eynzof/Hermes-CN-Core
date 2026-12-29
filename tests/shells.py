"""Locate a real POSIX shell for a test that has to run a shell script.

A bare ``"bash"`` argv is not PATH-resolved on Windows: ``CreateProcess`` searches the
application directory, then ``System32``, before it searches ``PATH``. So
``subprocess.run(["bash", "-c", script])`` runs ``C:\\Windows\\System32\\bash.exe`` — the
WSL launcher — even when PATH's first entry is Git for Windows. WSL then executes the
script in a different world (its ``/mnt/d/...`` view of the checkout, its own ``$HOME``)
or fails outright ("getpgid"/"getpwnam(user) failed"), and the test asserts against
output the product never produced.

Resolving through :func:`shutil.which` keeps the shell that ``PATH`` names — Git for
Windows on a developer box, ``/bin/bash`` on the POSIX lanes.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

_SYSTEM_BASH_MARKERS = ("system32", "windowsapps")


def bash() -> str:
    """Absolute path to a bash that runs shell scripts (the bare name when none is found).

    Never returns System32's WSL launcher when another bash exists: on the Windows CI
    runners ``PATH`` can start with the WindowsApps shim, which prints a UTF-16 "no
    installed distributions" notice and exits 1. The Git for Windows install is the
    fallback there. On POSIX this is just the ``PATH`` one (``/bin/bash``).
    """
    found = shutil.which("bash")
    if sys.platform == "win32" and (
        not found or any(marker in found.lower() for marker in _SYSTEM_BASH_MARKERS)
    ):
        for rel in (("Git", "bin", "bash.exe"), ("Git", "usr", "bin", "bash.exe")):
            candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")).joinpath(*rel)
            if candidate.exists():
                return str(candidate)
    return found or "bash"