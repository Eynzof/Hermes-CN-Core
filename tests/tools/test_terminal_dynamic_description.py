"""Tests for the runtime-adaptive terminal-tool description (PowerShell vs bash).

[CN-fork] P-016/P-058 on v0.23.6: ``_detect_shell_for_description`` reports the shell
``terminal_backends.local._resolve_shell`` picks (its Git Bash → pwsh → powershell order is
covered by ``tests/tools/test_shell_resolution.py``), and ``_build_dynamic_terminal_description``
appends a PowerShell note to the static description only when PowerShell actually runs the
local commands. The old platform.system()/shutil.which probe is gone.
"""

from unittest import mock

import pytest

from tools.registry import registry
from tools.terminal_tool import (
    _PWSH_DESCRIPTION_NOTE,
    TERMINAL_TOOL_DESCRIPTION,
    _build_dynamic_terminal_description,
    _detect_shell_for_description,
)

LOCAL = "terminal_backends.local"


@pytest.fixture(autouse=True)
def _clear_detect_cache():
    """``_detect_shell_for_description`` is lru_cached — reset around each test."""
    _detect_shell_for_description.cache_clear()
    yield
    _detect_shell_for_description.cache_clear()


def test_detect_non_windows_is_bash_without_resolving(monkeypatch):
    monkeypatch.setattr(f"{LOCAL}._IS_WINDOWS", False)
    with mock.patch(f"{LOCAL}._resolve_shell") as resolve:
        assert _detect_shell_for_description() == "bash"
        resolve.assert_not_called()


@pytest.mark.parametrize("shell", ["bash", "pwsh", "powershell"])
def test_detect_windows_reports_the_resolved_shell(monkeypatch, shell):
    monkeypatch.setattr(f"{LOCAL}._IS_WINDOWS", True)
    with mock.patch(f"{LOCAL}._resolve_shell", return_value=(shell, "/path")):
        assert _detect_shell_for_description() == shell


def test_detect_never_raises(monkeypatch):
    """An unknown HERMES_SHELL_TYPE makes _resolve_shell raise; the description stays bash."""
    monkeypatch.setattr(f"{LOCAL}._IS_WINDOWS", True)
    with mock.patch(f"{LOCAL}._resolve_shell", side_effect=RuntimeError("Unknown HERMES_SHELL_TYPE")):
        assert _detect_shell_for_description() == "bash"


def test_detect_is_cached_until_cleared(monkeypatch):
    monkeypatch.setattr(f"{LOCAL}._IS_WINDOWS", True)
    with mock.patch(f"{LOCAL}._resolve_shell", return_value=("pwsh", "/p")) as resolve:
        assert _detect_shell_for_description() == "pwsh"
        assert _detect_shell_for_description() == "pwsh"
        assert resolve.call_count == 1
    _detect_shell_for_description.cache_clear()
    with mock.patch(f"{LOCAL}._resolve_shell", return_value=("bash", "/b")):
        assert _detect_shell_for_description() == "bash"


@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_build_appends_the_powershell_note(shell):
    with mock.patch("tools.terminal_tool._get_env_config", return_value={"env_type": "local"}), \
         mock.patch("tools.terminal_tool._detect_shell_for_description", return_value=shell):
        override = _build_dynamic_terminal_description()
    assert override == {"description": TERMINAL_TOOL_DESCRIPTION + _PWSH_DESCRIPTION_NOTE[shell]}
    assert "PowerShell" in override["description"]


def test_build_keeps_static_schema_for_bash():
    with mock.patch("tools.terminal_tool._get_env_config", return_value={"env_type": "local"}), \
         mock.patch("tools.terminal_tool._detect_shell_for_description", return_value="bash"):
        assert _build_dynamic_terminal_description() is None


def test_build_keeps_static_schema_for_non_local_backends():
    """Only the local backend runs PowerShell; docker/ssh/... keep the plain description."""
    with mock.patch("tools.terminal_tool._get_env_config", return_value={"env_type": "docker"}), \
         mock.patch("tools.terminal_tool._detect_shell_for_description", return_value="pwsh") as detect:
        assert _build_dynamic_terminal_description() is None
        detect.assert_not_called()


def test_terminal_registered_with_dynamic_override():
    from tools.registry import discover_builtin_tools

    discover_builtin_tools()
    entry = registry.get_entry("terminal")
    assert entry is not None
    assert entry.dynamic_schema_overrides is _build_dynamic_terminal_description
