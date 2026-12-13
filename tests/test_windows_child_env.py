"""The shared child-env helper: a native-Windows child starts, and stays in its sandbox."""

import os
from pathlib import Path

from tests.windows_child_env import child_env_allowlist, windows_home_env


def _sandbox_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    return home


def test_names_are_the_allowlist_and_nothing_else(tmp_path):
    base = {"PATH": "/bin", "SECRET": "leak-me", "MY_VAR": "keep-me"}
    env = child_env_allowlist(["PATH", "MY_VAR"], base=base)
    assert env["PATH"] == "/bin" and env["MY_VAR"] == "keep-me"
    assert "SECRET" not in env


def test_windows_child_keeps_the_loader_block_and_lands_in_the_sandbox(tmp_path):
    home = _sandbox_home(tmp_path)
    base = {"PATH": "/bin", "SYSTEMROOT": r"C:\Windows", "PATHEXT": ".EXE;.CMD", "HOME": "/elsewhere"}
    env = child_env_allowlist(["PATH"], base=base, home=home)
    assert env["PATH"] == "/bin"
    assert env["HOME"] == str(home)
    if os.name == "nt":
        # Without SYSTEMROOT a Python child cannot initialise Winsock (WinError 10106), and
        # Path.home() reads USERPROFILE/HOMEDRIVE+HOMEPATH, never HOME.
        assert env["SYSTEMROOT"] == r"C:\Windows"
        assert env["PATHEXT"] == ".EXE;.CMD"
        assert env["USERPROFILE"] == str(home)
        assert env["HOMEDRIVE"] + env["HOMEPATH"] == str(home)
        assert env["APPDATA"].startswith(str(home)) and env["LOCALAPPDATA"].startswith(str(home))


def test_windows_names_match_case_insensitively():
    base = {"Path": r"C:\bin", "SystemRoot": r"C:\Windows"}
    env = child_env_allowlist(["PATH", "SYSTEMROOT"], base=base)
    if os.name == "nt":
        assert set(env) == {"Path", "SystemRoot"}
    else:
        # POSIX env names are case-sensitive; the helper only adds what the caller named.
        assert "Path" not in env and "SystemRoot" not in env


def test_posix_adds_only_home(tmp_path):
    home = _sandbox_home(tmp_path)
    env = child_env_allowlist(["PATH"], base={"PATH": "/bin", "USERPROFILE": "/leak"}, home=home)
    if os.name != "nt":
        assert env == {"PATH": "/bin", "HOME": str(home)}
        assert windows_home_env(home) == {}


def test_home_block_is_empty_off_windows(tmp_path):
    if os.name != "nt":
        assert windows_home_env(_sandbox_home(tmp_path)) == {}