"""CN fork P-103: setup lines must not make every PowerShell command "fail".

``Get-Command -Name pwsh -ErrorAction SilentlyContinue`` still records an
entry in ``$Error`` when PowerShell 7 is not installed (the common case on
Windows 10/11 with only Windows PowerShell 5.1). The wrappers then reported
``exit_code=1`` for every cmdlet-only command (``echo``, ``Get-Location``,
``dir`` ...), because ``$LASTEXITCODE`` was ``$null`` and ``$Error.Count > 0``.
"""

from __future__ import annotations

import shutil
import subprocess
from unittest.mock import patch

import pytest

from terminal_backends.local import LocalEnvironment, _build_powershell_background_script
from terminal_backends import powershell_session


def _foreground_script(command: str = "Write-Output hello") -> str:
    with patch("terminal_backends.local.refresh_env_from_registry"):
        env = LocalEnvironment(cwd=".", timeout=30)
    env._shell_type = "powershell"
    return env._wrap_command_powershell(command, ".")


def _assert_clean(script: str) -> None:
    assert "-ErrorAction SilentlyContinue) { $PSNativeCommandArgumentPassing" not in script
    assert "Get-Command -Name pwsh -ErrorAction Ignore" in script
    clear = script.index("$Error.Clear()")
    assert clear < script.index("Invoke-Expression")
    assert clear > script.index("Get-Command -Name pwsh")


def test_foreground_wrapper_clears_setup_errors():
    _assert_clean(_foreground_script())


def test_background_wrapper_clears_setup_errors():
    _assert_clean(_build_powershell_background_script("Write-Output hello", ".", "powershell"))


def test_session_preamble_and_per_command_reset():
    assert "Get-Command -Name pwsh -ErrorAction Ignore" in powershell_session._INIT_SCRIPT
    assert "SilentlyContinue)" not in powershell_session._INIT_SCRIPT


@pytest.mark.skipif(
    not (shutil.which("powershell") or shutil.which("pwsh")),
    reason="needs a PowerShell binary",
)
def test_cmdlet_only_command_exits_zero_end_to_end(tmp_path):
    exe = shutil.which("powershell") or shutil.which("pwsh")
    script = _build_powershell_background_script(
        "Write-Output hello", str(tmp_path), "powershell"
    )
    # Make the pwsh probe fail even where PowerShell 7 is installed.
    script = script.replace("Get-Command -Name pwsh", "Get-Command -Name hermes-no-such-pwsh")
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert "hello" in proc.stdout
    assert proc.returncode == 0, proc.stdout + proc.stderr
