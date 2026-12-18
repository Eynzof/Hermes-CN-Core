"""[CN-fork] P-131: a background command gets the Git Bash rewrite a foreground one gets.

``ProcessRegistry.spawn_local`` builds its own ``bash -lic`` argv, so before this fix a
``background=true`` command skipped bash_fix: ``echo x > C:\\Users\\me\\out`` wrote a file
literally named ``C:Usersmeout`` and reported success (dev-fix 468dee0f4a1).
"""

from __future__ import annotations

import pytest

import terminal_backends.process_registry_windows_shell as ws
from terminal_backends.sudo import _rewrite_compound_background


def test_powershell_background_command_is_left_alone(monkeypatch):
    """PowerShell builds its argv from ``session.command``; the helper must not touch the
    command or ask for a bash (``_find_shell`` raises on a machine without Git Bash)."""
    monkeypatch.setattr(ws, "_resolve_shell", lambda: ("pwsh", "C:/Program Files/PowerShell/7/pwsh.exe"))
    monkeypatch.setattr(ws, "fix_bash_command", lambda c: pytest.fail("bash_fix ran for PowerShell"))
    command = r"echo x > C:\Users\me\out.txt"
    assert ws._git_bash_background_command(command) == command


@pytest.mark.platforms("windows")
def test_native_redirect_target_loses_its_backslashes_under_git_bash(monkeypatch):
    monkeypatch.setattr(ws, "_resolve_shell", lambda: ("bash", r"C:\Program Files\Git\bin\bash.exe"))
    fixed = ws._git_bash_background_command(r"echo x > C:\Users\me\out.txt")
    assert "\\" not in fixed
    assert fixed.endswith("Users/me/out.txt")


@pytest.mark.platforms("windows")
def test_rewrite_runs_after_the_compound_background_rewrite(monkeypatch):
    """Same order as the foreground path: ``A && B &`` becomes ``A && { B & }`` first, and
    bash_fix keeps the braces while it fixes the native path."""
    monkeypatch.setattr(ws, "_resolve_shell", lambda: ("bash", r"C:\Program Files\Git\bin\bash.exe"))
    fixed = ws._git_bash_background_command(_rewrite_compound_background(r"cd C:\proj && node server.js &"))
    assert fixed.endswith("&& { node server.js & }")
    assert "\\" not in fixed
