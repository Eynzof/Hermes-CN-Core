"""[CN-fork] Windows 系统提示里的 shell 提示随 terminal.shell 配置切换（P-016 / P-019 / P-058）。

从 tests/agent/test_prompt_builder.py 迁出：官方 v0.23.6 的 build_environment_hints() 在
Windows 上只给 bash 提示（_WINDOWS_BASH_SHELL_HINT），fork 支持 terminal.shell =
auto/bash/pwsh/powershell，并按 git-bash → pwsh → powershell 5.1 自动探测。
依赖 agent/prompt_builder.py 保留 fork 的 _WINDOWS_PWSH_SHELL_HINT / _WINDOWS_POWERSHELL_SHELL_HINT
与 _clear_backend_probe_cache()；v0.23.6 本地后端搬到 terminal_backends/local.py，打桩目标随之改为
terminal_backends.local._IS_WINDOWS / _find_bash。
"""

import terminal_backends.local  # noqa: F401  imported before tests fake sys.platform=win32 (it would need msvcrt)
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
            "terminal_backends.local._find_bash", lambda **kw: None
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
            "terminal_backends.local._find_bash", lambda **kw: None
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
            "terminal_backends.local._find_bash",
            lambda **kw: r"C:\Program Files\Git\bin\bash.exe",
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
            "terminal_backends.local._find_bash", lambda **kw: None
        )
        _pb._clear_backend_probe_cache()
        result = _pb.build_environment_hints()
        # Unknown value should behave like auto when git-bash and pwsh are absent.
        assert _WINDOWS_POWERSHELL_SHELL_HINT in result
        assert _WINDOWS_BASH_SHELL_HINT not in result
