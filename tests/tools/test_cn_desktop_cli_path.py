"""[CN-fork] P-111: the desktop's `hermes` launcher dir stays first on the terminal PATH."""

import os
import stat
import sys

import pytest

_posix_only = pytest.mark.skipif(sys.platform == "win32", reason="bash snapshot path is POSIX")


def _make_cli(dir_path, label):
    dir_path.mkdir(parents=True, exist_ok=True)
    exe = dir_path / "hermes"
    exe.write_text(f"#!/bin/sh\necho {label}\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return dir_path


@_posix_only
def test_wrap_command_repins_cli_dir_after_snapshot(tmp_path, monkeypatch):
    from terminal_backends.local import LocalEnvironment

    desktop_bin = _make_cli(tmp_path / "Application Support" / "desktop-bin", "desktop")
    other_bin = _make_cli(tmp_path / "local-bin", "other")
    monkeypatch.setenv("HERMES_DESKTOP_CLI_DIR", str(desktop_bin))
    # Simulate a login profile that pushes another install ahead of desktop-bin.
    monkeypatch.setenv("PATH", f"{desktop_bin}:/usr/bin:/bin")
    env = LocalEnvironment(cwd=str(tmp_path))
    try:
        # The login snapshot / a previous command put another install first.
        env.execute(f'export PATH="{other_bin}:$PATH"')
        r1 = env.execute("hermes")
        r2 = env.execute("hermes; echo \"$PATH\"")
    finally:
        env.cleanup()
    assert r1["output"].strip().splitlines()[0] == "desktop"
    lines = r2["output"].strip().splitlines()
    assert lines[0] == "desktop"
    parts = lines[1].split(":")
    assert parts[0] == str(desktop_bin)
    assert parts.count(str(desktop_bin)) == 1  # no growth across re-dumped snapshots
    assert str(other_bin) in parts


@_posix_only
def test_no_var_no_change(tmp_path, monkeypatch):
    from terminal_backends.local import LocalEnvironment

    other_bin = _make_cli(tmp_path / "local-bin", "other")
    monkeypatch.delenv("HERMES_DESKTOP_CLI_DIR", raising=False)
    monkeypatch.setenv("PATH", f"{other_bin}:/usr/bin:/bin")
    env = LocalEnvironment(cwd=str(tmp_path))
    try:
        env.execute(f'export PATH="{other_bin}:$PATH"')
        r = env.execute("hermes; echo \"$PATH\"")
    finally:
        env.cleanup()
    lines = r["output"].strip().splitlines()
    assert lines[0] == "other"
    assert lines[1].split(":")[0] == str(other_bin)


def test_registry_refresh_keeps_desktop_cli_dir_first(monkeypatch):
    """Windows: refresh_env_from_registry replaces PATH; desktop-bin must survive."""
    from terminal_backends import windows_env as we

    fake_winreg = type("W", (), {"HKEY_LOCAL_MACHINE": 1, "HKEY_CURRENT_USER": 2, "REG_EXPAND_SZ": 2, "REG_SZ": 1})
    monkeypatch.setattr(we, "winreg", fake_winreg)
    monkeypatch.setattr(we.sys, "platform", "win32")
    values = {
        (1, "Path"): (r"C:\Windows\system32;C:\Windows", 1),
        (2, "Path"): (r"C:\Users\u\.local\bin", 1),
    }
    monkeypatch.setattr(we, "_read_registry_value", lambda hive, key, name: values.get((hive, name), (None, None)))
    monkeypatch.setattr(we, "_expand_registry_string", lambda v: v)
    desktop_bin = r"C:\Users\u\AppData\Roaming\cn.org.hermesagent.desktop\runtime\desktop-bin"
    monkeypatch.setenv("HERMES_DESKTOP_CLI_DIR", desktop_bin)
    monkeypatch.setenv("PATH", "")
    we._do_refresh_env_from_registry()
    parts = os.environ["PATH"].split(";")
    assert parts[0] == desktop_bin
    assert r"C:\Users\u\.local\bin" in parts

    monkeypatch.delenv("HERMES_DESKTOP_CLI_DIR")
    we._do_refresh_env_from_registry()
    assert os.environ["PATH"].split(";")[0] == r"C:\Windows\system32"


def test_git_bash_gets_msys_form_of_the_dir(monkeypatch):
    from terminal_backends import local as local_mod

    monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
    monkeypatch.setenv("HERMES_DESKTOP_CLI_DIR", r"C:\Users\u\AppData\Roaming\cn.org.hermesagent.desktop\runtime\desktop-bin")
    env = local_mod.LocalEnvironment.__new__(local_mod.LocalEnvironment)
    assert env._desktop_cli_dir_for_shell() == "/c/Users/u/AppData/Roaming/cn.org.hermesagent.desktop/runtime/desktop-bin"
    monkeypatch.delenv("HERMES_DESKTOP_CLI_DIR")
    assert env._desktop_cli_dir_for_shell() is None


def test_remote_backends_never_pin(monkeypatch):
    from terminal_backends.environment import BaseEnvironment

    monkeypatch.setenv("HERMES_DESKTOP_CLI_DIR", "/somewhere/desktop-bin")
    assert BaseEnvironment._desktop_cli_dir_for_shell(object()) is None
