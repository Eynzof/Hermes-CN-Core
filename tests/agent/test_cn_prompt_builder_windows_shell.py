"""[CN-fork] Windows 系统提示里的 shell 提示随 terminal.shell 配置切换（P-016 / P-019 / P-058）。

从 tests/agent/test_prompt_builder.py 迁出：官方 v0.23.6 的 build_environment_hints() 在
Windows 上只给 bash 提示（_WINDOWS_BASH_SHELL_HINT），fork 支持 terminal.shell =
auto/bash/pwsh/powershell，并按 git-bash → pwsh → powershell 5.1 自动探测。
依赖 agent/prompt_builder.py 保留 fork 的 _WINDOWS_PWSH_SHELL_HINT / _WINDOWS_POWERSHELL_SHELL_HINT
与 _clear_backend_probe_cache()；v0.23.6 本地后端搬到 terminal_backends/local.py，打桩目标随之改为
terminal_backends.local._IS_WINDOWS，Git Bash 探测打桩在 pm.shell.bash
（P-129：提示和终端后端用同一个 _usable_git_bash，桩放在最底层才能抓到调用签名的偏差）。
"""

import terminal_backends.local  # imported before tests fake sys.platform=win32 (it would need msvcrt)
from agent.prompt_builder import (
    _WINDOWS_BASH_SHELL_HINT,
    _WINDOWS_POWERSHELL_SHELL_HINT,
    _WINDOWS_PWSH_SHELL_HINT,
)


class TestWindowsShellHintFromConfig:
    def test_build_environment_hints_shell_bash_uses_bash_hint(self, monkeypatch):
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "bash"}},
        )
        monkeypatch.setattr("shutil.which", lambda name: None)
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        assert _WINDOWS_BASH_SHELL_HINT in result
        assert _WINDOWS_POWERSHELL_SHELL_HINT not in result
        assert _WINDOWS_PWSH_SHELL_HINT not in result

    def test_build_environment_hints_shell_powershell_uses_ps51_hint(self, monkeypatch):
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "powershell"}},
        )
        monkeypatch.setattr("shutil.which", lambda name: None)
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        assert _WINDOWS_POWERSHELL_SHELL_HINT in result
        assert _WINDOWS_BASH_SHELL_HINT not in result
        assert _WINDOWS_PWSH_SHELL_HINT not in result

    def test_build_environment_hints_shell_auto_detects_pwsh(self, monkeypatch):
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "auto"}},
        )
        monkeypatch.setattr("shutil.which", lambda name: "pwsh" if name == "pwsh" else None)
        # no git-bash → pwsh hint
        monkeypatch.setattr("terminal_backends.local._IS_WINDOWS", True)
        monkeypatch.setattr(
            "pm.shell.bash", lambda: None
        )
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        assert _WINDOWS_PWSH_SHELL_HINT in result
        assert _WINDOWS_POWERSHELL_SHELL_HINT not in result
        assert _WINDOWS_BASH_SHELL_HINT not in result

    def test_build_environment_hints_shell_auto_falls_back_to_ps51(self, monkeypatch):
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "auto"}},
        )
        monkeypatch.setattr("shutil.which", lambda name: None)
        # no git-bash, no pwsh → PS5.1 hint
        monkeypatch.setattr("terminal_backends.local._IS_WINDOWS", True)
        monkeypatch.setattr(
            "pm.shell.bash", lambda: None
        )
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        assert _WINDOWS_POWERSHELL_SHELL_HINT in result
        assert _WINDOWS_PWSH_SHELL_HINT not in result
        assert _WINDOWS_BASH_SHELL_HINT not in result

    def test_build_environment_hints_auto_with_git_bash_uses_bash_hint(self, monkeypatch):
        """auto + working git-bash → bash hint (git-bash-first default)."""
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "auto"}},
        )
        monkeypatch.setattr("shutil.which", lambda name: None)
        monkeypatch.setattr("terminal_backends.local._IS_WINDOWS", True)
        monkeypatch.setattr(
            "pm.shell.bash",
            lambda: r"C:\Program Files\Git\bin\bash.exe",
        )
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        assert _WINDOWS_BASH_SHELL_HINT in result
        assert _WINDOWS_POWERSHELL_SHELL_HINT not in result
        assert _WINDOWS_PWSH_SHELL_HINT not in result

    def test_build_environment_hints_shell_bash_is_ignored_on_non_windows(self, monkeypatch):
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "bash"}},
        )
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        assert _WINDOWS_BASH_SHELL_HINT not in result
        assert _WINDOWS_POWERSHELL_SHELL_HINT not in result
        assert _WINDOWS_PWSH_SHELL_HINT not in result

    def test_build_environment_hints_shell_invalid_value_falls_back_to_auto(self, monkeypatch):
        import agent.prompt_builder as _pb
        import sys
        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"terminal": {"shell": "zsh"}},
        )
        monkeypatch.setattr("shutil.which", lambda name: None)
        monkeypatch.setattr("terminal_backends.local._IS_WINDOWS", True)
        monkeypatch.setattr(
            "pm.shell.bash", lambda: None
        )
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        # Unknown value should behave like auto when git-bash and pwsh are absent.
        assert _WINDOWS_POWERSHELL_SHELL_HINT in result
        assert _WINDOWS_BASH_SHELL_HINT not in result


class TestWindowsShellHintMatchesTheTerminal:
    """[CN-fork] P-129: with ``terminal.shell: auto`` the hint names the shell ``_resolve_shell`` runs."""

    @staticmethod
    def _hint_and_shell(monkeypatch, *, git_bash, pwsh):
        import sys

        import agent.prompt_builder as _pb
        from terminal_backends import local

        monkeypatch.setattr(_pb, "is_wsl", lambda: False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.delenv("HERMES_SHELL_TYPE", raising=False)
        monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"terminal": {"shell": "auto"}})
        monkeypatch.setattr(local, "_IS_WINDOWS", True)
        monkeypatch.setattr("pm.shell.bash", lambda: git_bash)
        monkeypatch.setattr(local, "_find_pwsh", lambda: pwsh)
        monkeypatch.setattr("shutil.which", lambda name: pwsh if name in ("pwsh", "pwsh.exe") else None)
        _pb._clear_backend_probe_cache()
        return _pb.build_environment_hints(), local._resolve_shell()[0]

    def test_git_bash_present_gives_the_bash_hint_through_the_real_probe(self, monkeypatch):
        hints, shell = self._hint_and_shell(monkeypatch, git_bash=r"C:\Program Files\Git\bin\bash.exe",
                                            pwsh=r"C:\Program Files\PowerShell\7\pwsh.exe")
        assert shell == "bash"
        assert _WINDOWS_BASH_SHELL_HINT in hints
        assert _WINDOWS_PWSH_SHELL_HINT not in hints
        assert _WINDOWS_POWERSHELL_SHELL_HINT not in hints

    def test_no_git_bash_with_pwsh_gives_the_pwsh_hint(self, monkeypatch):
        hints, shell = self._hint_and_shell(monkeypatch, git_bash=None,
                                            pwsh=r"C:\Program Files\PowerShell\7\pwsh.exe")
        assert shell == "pwsh"
        assert _WINDOWS_PWSH_SHELL_HINT in hints
        assert _WINDOWS_BASH_SHELL_HINT not in hints

    def test_no_git_bash_no_pwsh_gives_the_ps51_hint(self, monkeypatch):
        hints, shell = self._hint_and_shell(monkeypatch, git_bash=None, pwsh=None)
        assert shell == "powershell"
        assert _WINDOWS_POWERSHELL_SHELL_HINT in hints
        assert _WINDOWS_BASH_SHELL_HINT not in hints

    def test_the_probe_is_called_with_its_real_signature(self):
        import inspect

        from terminal_backends.local import _usable_git_bash

        assert not inspect.signature(_usable_git_bash).parameters
