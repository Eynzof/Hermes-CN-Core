"""Tests for the kimix ``bash_tool`` win32 features ported into
``terminal_backends/local.py``.

[CN-fork] v0.23.6: Git Bash discovery (git.exe chain, macOS candidates, ``_find_bash_posix``) and the
startup-script encoder were replaced by the official ``pm.shell.bash()`` discovery; only the MSYSTEM
neutralization, the install-marker probe and the ``_wrap_command`` wiring remain here (``_run_bash``
spawns the official ``_find_bash()``, the same ``pm.shell.bash()`` source ``_resolve_shell`` uses).

Covers (bash_report.md Section B):
- B.1 ``_encode_startup_script`` — base64+gzip self-decoding one-liner.
- B.2 ``_with_msystem_neutralized`` + ``_MSYSTEM_NEUTRALIZE_PREFIX``.
- B.3 ``_is_git_bash_install`` — ``<root>/cmd/git.exe`` marker probe.
- B.4 git.exe discovery chain — ``_where_git_executables``,
  ``_git_bash_candidate_from_git_path``, ``_git_exec_path``,
  ``_git_install_root_from_exec_path``, ``_git_bash_candidates_from_exec_path``
  plus their wiring into ``_find_bash``.
- B.6 macOS bash candidates — ``_bash_candidates_macos``,
  ``_bash_candidates_system``, ``_git_bash_for_macos`` and the darwin branch
  of ``_find_bash_posix``.
- Wiring: MSYSTEM neutralization inside ``LocalEnvironment._wrap_command``,
  and ``_run_bash`` spawning the resolved ``self._shell_path``.

Path-shape note: ``_is_git_bash_install`` and the discovery chain are Windows
path parsers (backslash split), so the marker-probe tests pass Windows-form
paths and patch ``os.path.isfile`` — this keeps them platform-independent the
same way the bash_fix suite patches ``sys.platform``.
"""

import base64
import gzip
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import terminal_backends.local as local_mod
from terminal_backends.local import (
    LocalEnvironment,
    _MSYSTEM_NEUTRALIZE_PREFIX,
    _is_git_bash_install,
    _with_msystem_neutralized,
)


class TestIsGitBashInstall:
    def test_bin_layout_true(self, monkeypatch):
        monkeypatch.setattr(
            local_mod.os.path, "isfile", lambda p: p == r"C:\git\cmd\git.exe"
        )
        assert _is_git_bash_install(r"C:\Git\bin\bash.exe") is True

    def test_usr_bin_layout_true(self, monkeypatch):
        monkeypatch.setattr(
            local_mod.os.path, "isfile", lambda p: p == r"C:\git\cmd\git.exe"
        )
        assert _is_git_bash_install(r"C:\Git\usr\bin\bash.exe") is True

    def test_missing_marker_false(self):
        # No cmd\git.exe marker anywhere -> not a Git for Windows install.
        assert _is_git_bash_install(r"C:\Git\bin\bash.exe") is False

    def test_non_bash_path_false(self):
        assert _is_git_bash_install(r"C:\Program Files\PowerShell\7\pwsh.exe") is False

    def test_empty_path_false(self):
        assert _is_git_bash_install("") is False

    def test_drive_anchor_not_drive_relative(self, monkeypatch):
        """The marker probe must be drive-anchored (C:\\...), never the
        drive-relative ``C:...`` form that resolves against the per-drive CWD."""
        seen = []

        def fake_isfile(p):
            seen.append(p)
            return False

        monkeypatch.setattr(local_mod.os.path, "isfile", fake_isfile)
        assert _is_git_bash_install(r"C:\Git\bin\bash.exe") is False
        assert seen and seen[0].startswith("C:\\"), seen


# ---------------------------------------------------------------------------
# B.2 — _with_msystem_neutralized
# ---------------------------------------------------------------------------

class TestWithMsystemNeutralized:
    def test_prefix_constant(self):
        assert _MSYSTEM_NEUTRALIZE_PREFIX == "export MSYSTEM=; "

    def test_win32_git_bash_gets_prefix(self, monkeypatch):
        monkeypatch.setattr(local_mod.sys, "platform", "win32")
        monkeypatch.setattr(
            local_mod.os.path, "isfile", lambda p: p == r"C:\git\cmd\git.exe"
        )
        result = _with_msystem_neutralized("echo hi", r"C:\Git\bin\bash.exe")
        assert result == "export MSYSTEM=; echo hi"

    def test_non_git_bash_unchanged(self, monkeypatch):
        monkeypatch.setattr(local_mod.sys, "platform", "win32")
        monkeypatch.setattr(local_mod.os.path, "isfile", lambda p: False)
        # Real MSYS2 bash: no cmd\git.exe marker -> MSYSTEM left alone.
        assert (
            _with_msystem_neutralized("echo hi", r"C:\MSYS2\usr\bin\bash.exe")
            == "echo hi"
        )

    def test_non_win32_unchanged_even_for_git_bash(self, monkeypatch):
        monkeypatch.setattr(local_mod.sys, "platform", "linux")
        monkeypatch.setattr(local_mod.os.path, "isfile", lambda p: True)
        assert _with_msystem_neutralized("echo hi", r"C:\Git\bin\bash.exe") == "echo hi"

    def test_none_bash_path_unchanged(self, monkeypatch):
        monkeypatch.setattr(local_mod.sys, "platform", "win32")
        assert _with_msystem_neutralized("echo hi", None) == "echo hi"

    def test_empty_command_still_gets_prefix(self, monkeypatch):
        monkeypatch.setattr(local_mod.sys, "platform", "win32")
        monkeypatch.setattr(
            local_mod.os.path, "isfile", lambda p: p == r"C:\git\cmd\git.exe"
        )
        assert _with_msystem_neutralized("", r"C:\Git\bin\bash.exe") == "export MSYSTEM=; "


# ---------------------------------------------------------------------------
# B.4 — git.exe discovery chain (pure path derivation)
# ---------------------------------------------------------------------------

class TestWrapCommandMsystemNeutralized:
    def _make_env(self, tmp_path, monkeypatch):
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
        monkeypatch.setattr(local_mod.sys, "platform", "win32")
        with patch.object(
            LocalEnvironment, "init_session", autospec=True, return_value=None
        ):
            env = LocalEnvironment(cwd=str(tmp_path), timeout=10)
        env._shell_type = "bash"
        env._shell_path = r"C:\Git\bin\bash.exe"
        return env

    def test_win32_git_bash_embeds_msystem_prefix(self, tmp_path, monkeypatch):
        env = self._make_env(tmp_path, monkeypatch)
        seen = {}

        def fake_neutralize(cmd, bash_path):
            seen["cmd"] = cmd
            seen["bash"] = bash_path
            return "export MSYSTEM=; " + cmd

        monkeypatch.setattr(local_mod, "_with_msystem_neutralized", fake_neutralize)
        wrapped = env._wrap_command("echo hi", str(tmp_path))

        # The prefix lands inside the eval'd region of the base wrapper.
        assert "export MSYSTEM=; echo hi" in wrapped
        assert seen["bash"] == r"C:\Git\bin\bash.exe"
        assert seen["cmd"] == "echo hi"

    def test_non_win32_skips_msystem(self, tmp_path, monkeypatch):
        env = self._make_env(tmp_path, monkeypatch)
        monkeypatch.setattr(local_mod.sys, "platform", "linux")
        called = []
        monkeypatch.setattr(
            local_mod,
            "_with_msystem_neutralized",
            lambda cmd, bash: called.append(cmd) or cmd,
        )
        env._wrap_command("echo hi", str(tmp_path))
        assert called == []

    def test_powershell_shell_skips_msystem(self, tmp_path, monkeypatch):
        env = self._make_env(tmp_path, monkeypatch)
        env._shell_type = "powershell"
        called = []
        monkeypatch.setattr(
            local_mod,
            "_with_msystem_neutralized",
            lambda cmd, bash: called.append(cmd) or cmd,
        )
        with patch.object(
            LocalEnvironment,
            "_wrap_command_powershell",
            return_value="<pwsh wrapper>",
        ):
            wrapped = env._wrap_command("echo hi", str(tmp_path))
        assert wrapped == "<pwsh wrapper>"
        assert called == []

    def test_real_neutralize_guards_per_command(self, tmp_path, monkeypatch):
        """Integration: with a real Git Bash marker on disk the REAL
        _with_msystem_neutralized produces the prefix; without the marker it
        is a no-op."""
        install = tmp_path / "Git"
        (install / "cmd").mkdir(parents=True)
        (install / "cmd" / "git.exe").write_text("", encoding="utf-8")
        (install / "bin").mkdir()

        env = self._make_env(tmp_path, monkeypatch)
        env._shell_path = str(install / "bin" / "bash.exe")
        wrapped = env._wrap_command("echo hi", str(tmp_path))
        assert "export MSYSTEM=; echo hi" in wrapped

        env2 = self._make_env(tmp_path, monkeypatch)
        env2._shell_path = str(tmp_path / "plain" / "bin" / "bash.exe")
        wrapped2 = env2._wrap_command("echo hi", str(tmp_path))
        assert "export MSYSTEM=; " not in wrapped2
