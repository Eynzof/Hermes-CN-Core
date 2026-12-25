"""The terminal tool's runtime-adaptive description and ``shell`` enum.

``_detect_shell_for_description`` and ``_build_dynamic_terminal_description`` in
``tools/terminal_tool.py`` translate "what can this host run?" into the sentence
the model reads and into the ``shell`` enum it may choose from.

Host shape arrives as a :class:`terminal_backends.shell_modes.ShellProbes` value
(platform as data), so the Windows shapes are covered on any CI host without
patching ``sys.platform`` or ``platform.system``.  The host-native arms exercise
the real probes.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from terminal_backends import shell_modes as sm
from tools.registry import registry
from tools.terminal_tool import (
    TERMINAL_TOOL_DESCRIPTION,
    _build_dynamic_terminal_description,
    _detect_shell_for_description,
)

GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
PWSH7 = r"C:\Program Files\PowerShell\7\pwsh.exe"
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
POSIX_BASH = "/usr/bin/bash"


def _probes(
    *,
    windows: bool,
    bash: str | None = None,
    pwsh: str | None = None,
    powershell: str | None = None,
) -> sm.ShellProbes:
    if powershell is None and windows:
        powershell = PS51
    return sm.ShellProbes(
        is_windows=windows,
        find_bash=lambda **_: bash,
        find_bash_posix=lambda: bash or POSIX_BASH,
        find_pwsh=lambda: pwsh,
        find_powershell=lambda: powershell or "",
    )


WINDOWS_BOTH = _probes(windows=True, bash=GIT_BASH, pwsh=PWSH7)
WINDOWS_PWSH_ONLY = _probes(windows=True, bash=None, pwsh=PWSH7)
WINDOWS_PS51_ONLY = _probes(windows=True, bash=None, pwsh=None)
POSIX_BASH_ONLY = _probes(windows=False, bash=POSIX_BASH, pwsh=None)
POSIX_BOTH = _probes(windows=False, bash=POSIX_BASH, pwsh="/usr/bin/pwsh")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    sm.clear_cache()
    monkeypatch.delenv("HERMES_SHELL_TYPE", raising=False)
    yield
    sm.clear_cache()


# --------------------------------------------------------------------------- #
# _detect_shell_for_description — the shell a call WITHOUT `shell=` runs
# --------------------------------------------------------------------------- #
def test_detect_windows_with_git_bash_is_bash():
    assert _detect_shell_for_description(WINDOWS_BOTH) == "bash"


def test_detect_windows_without_git_bash_is_pwsh7_when_installed():
    assert _detect_shell_for_description(WINDOWS_PWSH_ONLY) == "pwsh"


def test_detect_windows_without_git_bash_or_pwsh7_is_windows_powershell():
    assert _detect_shell_for_description(WINDOWS_PS51_ONLY) == "powershell"


def test_detect_posix_is_bash():
    assert _detect_shell_for_description(POSIX_BASH_ONLY) == "bash"


def test_configured_pwsh_mode_is_reported_when_the_host_can_run_it(monkeypatch):
    monkeypatch.setenv("HERMES_SHELL_TYPE", "pwsh")
    assert _detect_shell_for_description(WINDOWS_BOTH) == "pwsh"


def test_configured_bash_mode_that_cannot_run_reports_the_shell_that_will_run(
    monkeypatch,
):
    """``terminal.shell: bash`` on a host without Git Bash runs PowerShell — say so."""
    monkeypatch.setenv("HERMES_SHELL_TYPE", "bash")
    assert _detect_shell_for_description(WINDOWS_PWSH_ONLY) == "pwsh"


def test_unknown_configured_mode_does_not_raise(monkeypatch):
    """A typo'd config value must not break schema assembly."""
    monkeypatch.setenv("HERMES_SHELL_TYPE", "fish")
    assert _detect_shell_for_description(WINDOWS_BOTH) in (
        "bash",
        "pwsh",
        "powershell",
    )


# --------------------------------------------------------------------------- #
# _build_dynamic_terminal_description — sentence + `shell` enum
# --------------------------------------------------------------------------- #
def test_build_names_both_modes_and_keeps_them_in_the_enum():
    out = _build_dynamic_terminal_description(WINDOWS_BOTH)
    desc = out["description"]
    assert 'shell="bash"' in desc and 'shell="pwsh"' in desc
    assert out["parameters"]["properties"]["shell"]["enum"] == [
        sm.MODE_AUTO,
        sm.MODE_BASH,
        sm.MODE_PWSH,
    ]
    assert out["parameters"]["properties"]["shell"]["default"] == sm.MODE_AUTO
    assert "ONE shell per command" in desc


def test_build_dual_host_leading_sentence_promises_neither_shell():
    desc = _build_dynamic_terminal_description(WINDOWS_BOTH)["description"]
    assert "bash (Git Bash / MSYS) or PowerShell on Windows" in desc
    assert '`shell="auto"` (the default) picks one per command' in desc
    assert "bash (Git Bash / MSYS) environment on Windows" not in desc


def test_build_windows_without_git_bash_drops_bash_from_the_enum():
    out = _build_dynamic_terminal_description(WINDOWS_PWSH_ONLY)
    desc = out["description"]
    assert out["parameters"]["properties"]["shell"]["enum"] == [sm.MODE_AUTO, sm.MODE_PWSH]
    assert "bash mode is disabled" in desc
    assert "Git Bash" in desc
    assert "no detection" in desc


def test_build_posix_without_powershell_drops_pwsh_from_the_enum():
    out = _build_dynamic_terminal_description(POSIX_BASH_ONLY)
    desc = out["description"]
    assert out["parameters"]["properties"]["shell"]["enum"] == [sm.MODE_AUTO, sm.MODE_BASH]
    assert 'Only `shell="bash"`' in desc
    assert "PowerShell mode is disabled" in desc
    assert "no detection" in desc


def test_build_powershell_uses_powershell_sentence():
    desc = _build_dynamic_terminal_description(WINDOWS_PS51_ONLY)["description"]
    assert "Windows PowerShell environment" in desc
    assert "down-levelled" in desc


def test_build_pwsh_uses_pwsh_sentence():
    desc = _build_dynamic_terminal_description(WINDOWS_PWSH_ONLY)["description"]
    assert "PowerShell 7 (pwsh)" in desc


def test_build_windows_bash_uses_git_bash_sentence():
    one_shell = _probes(windows=True, bash=GIT_BASH, pwsh=None, powershell="")
    desc = _build_dynamic_terminal_description(one_shell)["description"]
    assert "bash (Git Bash / MSYS) environment on Windows" in desc


def test_build_keeps_static_schema_for_non_local_backends():
    """Only the local backend runs host shells; docker/ssh/... keep the static schema."""
    with mock.patch("tools.terminal_tool._get_env_config", return_value={"env_type": "docker"}):
        assert _build_dynamic_terminal_description() is None


def test_static_description_contains_lead_sentence_rewritten_dynamically():
    assert (
        "Run shell commands on the OS/shell/backend named in your environment section."
        in TERMINAL_TOOL_DESCRIPTION
    )


def test_build_keeps_the_schema_serializable_for_api_calls():
    out = _build_dynamic_terminal_description(WINDOWS_PWSH_ONLY)
    json.dumps(out)
    assert out["parameters"]["type"] == "object"
    assert "command" in out["parameters"]["properties"]
    assert out["parameters"]["required"] == ["command"]


# --------------------------------------------------------------------------- #
# Host-native arms: the real probes on the machine running the suite
# --------------------------------------------------------------------------- #
@pytest.mark.platforms("windows")
def test_windows_host_description_matches_its_own_availability():
    out = _build_dynamic_terminal_description()
    available = sm.available_modes()
    assert out["parameters"]["properties"]["shell"]["enum"] == [
        sm.MODE_AUTO,
        *(m for m in sm.MODES if m in available),
    ]
    assert sm.MODE_PWSH in available
    assert "Windows" in out["description"]


@pytest.mark.platforms("posix")
def test_posix_host_offers_bash_and_says_so():
    out = _build_dynamic_terminal_description()
    assert sm.MODE_BASH in sm.available_modes()
    assert out["parameters"]["properties"]["shell"]["enum"][:2] == [sm.MODE_AUTO, sm.MODE_BASH]


# --------------------------------------------------------------------------- #
# Registry integration
# --------------------------------------------------------------------------- #
def test_terminal_registered_with_dynamic_override():
    from tools.registry import discover_builtin_tools

    discover_builtin_tools()
    entry = registry.get_entry("terminal")
    assert entry is not None
    import tools.terminal_tool as live_terminal_tool

    assert (
        entry.dynamic_schema_overrides
        is live_terminal_tool._build_dynamic_terminal_description
    )


def test_registry_schema_carries_the_shell_parameter():
    from tools.registry import discover_builtin_tools

    discover_builtin_tools()
    definitions = registry.get_definitions({"terminal"})
    schema = next(
        d["function"] for d in definitions if d["function"]["name"] == "terminal"
    )
    shell_spec = schema["parameters"]["properties"]["shell"]
    assert shell_spec["type"] == "string"
    assert set(shell_spec["enum"]) <= set(sm.SCHEMA_MODES)
