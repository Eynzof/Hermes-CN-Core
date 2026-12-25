"""Environment for spawning a real child process from a test.

Windows resolves ``Path.home()`` from USERPROFILE/HOMEDRIVE+HOMEPATH (never HOME),
and a Python child cannot initialise Winsock without SYSTEMROOT (``OSError
[WinError 10106]`` surfacing inside ``import _overlapped``). POSIX ignores the
extra names.

Contract for every caller:

* ``names`` is the caller's allowlist — the helper never widens it, so no secret
  or unrelated variable leaks into the child; it only adds the loader/home block
  below.
* Name matching is case-insensitive on Windows (``os.environ`` reports the case a
  variable was created with, so ``Op_Session`` arrives as ``OP_SESSION``).
* On Windows the loader block (SYSTEMROOT, SYSTEMDRIVE, WINDIR, COMSPEC, PATHEXT,
  NUMBER_OF_PROCESSORS, PROCESSOR_ARCHITECTURE, TEMP, TMP) is always kept —
  without it the child cannot even start an interpreter.
* ``home=`` repoints USERPROFILE, HOMEDRIVE, HOMEPATH, APPDATA and LOCALAPPDATA
  into the sandbox, and sets HOME too: POSIX tools read HOME, and git-bash reads
  it on Windows.
* Off Windows ``home=`` only sets HOME, and nothing else is added.
"""

from __future__ import annotations

import os
from pathlib import Path

_WINDOWS_HOME = ("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA")
_WINDOWS_LOADER = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "TEMP",
    "TMP",
)


def windows_home_env(home: Path) -> dict[str, str]:
    """The home variables a native-Windows child actually reads ({} elsewhere)."""
    if os.name != "nt":
        return {}
    home = Path(home)
    return {
        "USERPROFILE": str(home),
        "HOMEDRIVE": home.drive,
        "HOMEPATH": str(home)[len(home.drive):],
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
    }


def child_env_allowlist(names, *, base=None, home=None) -> dict[str, str]:
    """The parent env cut to ``names``, plus the Windows loader/home block."""
    source = os.environ if base is None else base
    wanted = {name.upper() for name in names}
    if home is not None:
        wanted.add("HOME")
    if os.name == "nt":
        wanted.update(_WINDOWS_LOADER)
        if home is not None:
            wanted.update(_WINDOWS_HOME)
        env = {k: v for k, v in source.items() if k.upper() in wanted}
    else:
        env = {k: v for k, v in source.items() if k in wanted}
    if home is not None:
        env["HOME"] = str(home)
        env.update(windows_home_env(home))
    return env

def windows_loader_env(base=None) -> dict[str, str]:
    """The loader block (SYSTEMROOT, SYSTEMDRIVE, WINDIR) from *base*, or ``{}`` off Windows.

    A ``clear=True`` env wipe removes it too, and on Windows OpenSSL's ``SSLContext()``
    then fails with ``[SSL] unknown error (0xa080024)`` because it cannot read the system
    certificate store. Tests that clear the environment keep these names.
    """
    if os.name != "nt":
        return {}
    source = os.environ if base is None else base
    return {name: source[name] for name in ("SystemRoot", "SystemDrive", "windir") if name in source}
