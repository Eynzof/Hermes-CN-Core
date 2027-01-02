"""Per-command MSYS path-conversion decision on Windows Git Bash.

Git Bash's default argv conversion turns a POSIX path (``/c/...`` or a
``/d/...`` path held in a shell variable) into the native spelling a native
program can open.  Disabling it globally (the old ``MSYS_NO_PATHCONV=1`` /
``MSYS2_ARG_CONV_EXCL=*`` defaults) breaks exactly that flow, while leaving it
ON breaks native Windows tools with single-slash switches (``tasklist /FO CSV``,
``cmd /c ...``, ``msiexec /i``).  The decision is therefore made per command by
``tools.environments.local.needs_msys_no_pathconv`` from the parsed command words.
"""

from __future__ import annotations

import sys
import uuid

import pytest

from tools.environments.local import needs_msys_no_pathconv

NATIVE_SLASH_COMMANDS = [
    "tasklist /FO CSV",
    "tasklist /SVC /NH",
    "cmd /c dir",
    "cmd.exe /d /c echo hi",
    "msiexec /i pkg.msi /qn",
    "schtasks /query /TN foo",
    "wmic process list",
    "reg query HKLM\\Software",
    "C:\\Windows\\System32\\tasklist.exe /FO CSV",
    "C:/Windows/System32/tasklist.exe /FO CSV",
    "echo hi && reg query HKLM",
    "echo $(schtasks /query)",
    "timeout 5 tasklist /FO CSV",
    "env FOO=1 msiexec /i x.msi",
    "bash -c 'tasklist /FO CSV'",
    # Native Windows administration/query tools with single-slash switches.
    "sc query state= all",
    "net use Z: \\\\server\\share",
    "netsh advfirewall show allprofiles",
    "netstat /ano",
    "certutil /hashfile x sha256",
    "sqlcmd /S srv /Q select",
    "nltest /dsgetdc:corp",
    "where /R . foo",
    # Unlisted native programs: .exe or a C:\Windows\... path plus a /switch arg.
    "C:\\Windows\\System32\\customtool.exe /FO CSV",
    "tool.exe /flag:value",
    "C:\\Windows\\System32\\customtool /FO CSV",
    # Git-Bash spellings of a Windows system path and UNC paths to known tools.
    "/c/Windows/System32/customtool /FO CSV",
    "/c/Windows/System32/customtool.exe /FO CSV",
    "\\\\server\\share\\tasklist /FO CSV",
    "\\\\server\\share\\customtool.exe /FO CSV",
]

ORDINARY_COMMANDS = [
    "",
    "python -m pkg build \"$scratch/input dir\"",
    "python -c \"print('tasklist')\"",
    "echo tasklist /FO CSV",
    "ls -la /tmp",
    "grep -rn foo src",
    "bash -c 'python script.py'",
    "timeout 5 python app.py --flag /tmp/x",
    "cat src\\bar\\baz.py",
    "$tool /FO CSV",
    "python -c \"import sys; print(sys.argv)\" /c/Users/x",
    # A POSIX path has a second slash: not a switch, so no opt-out.
    "python.exe /c/Users/x",
    "tool.exe /tmp/x",
    # A quoted switch is not a bare switch, so the .exe fallback stays off.
    'customtool.exe "/FO"',
    "customtool.exe '/FO'",
    # No single-slash switch argument.
    "python script.py /flag",
    "tool.exe --flag value",
    # The tool name inside data/arguments is not a command word.
    "echo C:\\Windows\\System32\\tasklist.exe /FO CSV",
]


@pytest.mark.parametrize("command", NATIVE_SLASH_COMMANDS)
def test_slash_flag_native_tool_commands_opt_out(command: str) -> None:
    assert needs_msys_no_pathconv(command) is True, command


@pytest.mark.parametrize("command", ORDINARY_COMMANDS)
def test_ordinary_commands_keep_msys_conversion_on(command: str) -> None:
    assert needs_msys_no_pathconv(command) is False, command


def test_decision_has_one_implementation_in_shell_compat() -> None:
    """``local_msys_pathconv`` delegates: both names give the same answer everywhere."""
    from tools.environments.shell_compat.msys_policy import msys_path_conversion_disabled

    for command in (*NATIVE_SLASH_COMMANDS, *ORDINARY_COMMANDS):
        assert needs_msys_no_pathconv(command) == msys_path_conversion_disabled(command), command


def test_malformed_command_never_raises_and_keeps_conversion_on() -> None:
    for command in ("echo 'unterminated", "if then fi ; ; ;", "bash -c '", "\\"):
        assert needs_msys_no_pathconv(command) is False, command



@pytest.mark.platforms("windows")
def test_real_git_bash_passes_native_path_with_space_and_unicode(tmp_path) -> None:
    """A POSIX path in a shell variable reaches native Python in a form it can open.

    The path has spaces and non-ASCII characters, and is not literal in the command
    (it is built by ``mktemp``), so only real MSYS conversion can produce a path
    ``Path.exists()`` resolves.
    """
    import shutil

    from tools.environments.local import LocalEnvironment, _find_bash

    if not _find_bash():
        pytest.skip("Git Bash is not available on this host")
    work = tmp_path / ("msys path α " + uuid.uuid4().hex[:6])
    work.mkdir()
    env = LocalEnvironment(cwd=str(work), timeout=60)
    py = sys.executable.replace("\\", "/")
    command = (
        'scratch="$(mktemp -d "$PWD/sub dir α.XXXX")"; '
        'f="$scratch/input file α.txt"; printf hi > "$f"; '
        f'"{py}" -c "import sys, pathlib; p=pathlib.Path(sys.argv[1]); '
        'print(sys.argv[1]); print(p.exists())" "$f"'
    )
    try:
        result = env.execute(command, timeout=60)
    finally:
        cleanup = getattr(env, "cleanup", None)
        if cleanup is not None:
            cleanup()
        else:
            shutil.rmtree(work, ignore_errors=True)
    assert result["returncode"] == 0, result["output"]
    lines = [line.strip() for line in result["output"].splitlines() if line.strip()]
    assert lines[-1] == "True", lines
    forwarded = lines[-2]
    assert forwarded[0].isalpha() and forwarded[1] == ":", forwarded  # native drive path, not /c/...


@pytest.mark.platforms("windows")
def test_real_git_bash_keeps_native_slash_flags(tmp_path) -> None:
    """``cmd /c echo ...`` still works: its command opts out of MSYS conversion."""
    from tools.environments.local import LocalEnvironment, _find_bash

    if not _find_bash():
        pytest.skip("Git Bash is not available on this host")
    env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    try:
        result = env.execute('cmd /c "echo msys-slash-flag-ok"', timeout=30)
    finally:
        cleanup = getattr(env, "cleanup", None)
        if cleanup is not None:
            cleanup()
    assert result["returncode"] == 0, result["output"]
    assert "msys-slash-flag-ok" in result["output"]
