"""Shared helpers for the remote config-backend tests."""

import os

# A spawned CLI needs the host's account and loader variables: Windows resolves Path.home()
# from USERPROFILE/HOMEDRIVE+HOMEPATH and cannot start a child at all without SYSTEMROOT
# (Winsock init) or COMSPEC/PATHEXT.
_WINDOWS_CHILD_ENV = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)
_BASE_CHILD_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "TZ", "PYTHONHASHSEED", "HERMES_TEST_ISOLATION",
)


def child_env_allowlist(base=None):
    """The parent env, cut down to what a spawned Hermes CLI legitimately needs."""
    source = os.environ if base is None else base
    names = set(_BASE_CHILD_ENV)
    if os.name == "nt":
        names.update(_WINDOWS_CHILD_ENV)
    return {k: v for k, v in source.items() if k in names}
