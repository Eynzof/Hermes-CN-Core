"""Shared helpers for the remote config-backend tests."""

from tests.windows_child_env import child_env_allowlist as _shared_child_env_allowlist

# What a spawned Hermes CLI legitimately needs from the parent. The Windows loader/home
# block (SYSTEMROOT, USERPROFILE, ...) is added by the shared helper:
# tests/windows_child_env.py.
_BASE_CHILD_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "TZ", "PYTHONHASHSEED", "HERMES_TEST_ISOLATION",
)


def child_env_allowlist(base=None, home=None):
    """The parent env, cut down to what a spawned Hermes CLI legitimately needs."""
    return _shared_child_env_allowlist(_BASE_CHILD_ENV, base=base, home=home)