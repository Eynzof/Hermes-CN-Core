"""Per-call shell mode: ``terminal(shell="bash" | "pwsh")``.

The terminal tool must be able to run BOTH shells when the host has them and must
refuse — loudly, without running the command — a shell mode the host cannot run:

* Windows + Git Bash + PowerShell  → ``shell="bash"`` (Git Bash) and
  ``shell="pwsh"`` (PowerShell 7, else Windows PowerShell 5.1) both work, in the
  same session and the same environment.
* Windows without Git Bash         → ``shell="bash"`` returns an error naming Git
  Bash, never silently runs PowerShell.
* POSIX without PowerShell         → ``shell="pwsh"`` returns an error naming
  PowerShell, never silently runs bash.

Host shape is injected as :class:`terminal_backends.shell_modes.ShellProbes`, so
cross-platform arms need no faked ``sys.platform``; live arms run the real shells
present on the host.
"""

from __future__ import annotations

import json
import os
import shutil
from types import SimpleNamespace

import pytest

from terminal_backends import shell_modes as sm
from terminal_backends.process_registry_shell import windows_spawn_argv
from tools.terminal_tool import (
    _plan_execution,
    _Rejected,
    _run_foreground,
    terminal_tool,
)

GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
POSIX_BASH = "/usr/bin/bash"


def _installed_pwsh7() -> str | None:
    for candidate in (
        r"C:\Program Files\PowerShell\7\pwsh.exe",
        r"C:\Program Files\PowerShell\7-preview\pwsh.exe",
    ):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("pwsh")


PWSH7 = _installed_pwsh7()


def _probes(
    *, windows: bool, bash: str | None = None, pwsh: str | None = None
) -> sm.ShellProbes:
    return sm.ShellProbes(
        is_windows=windows,
        find_bash=lambda **_: bash,
        find_bash_posix=lambda: bash or POSIX_BASH,
        find_pwsh=lambda: pwsh,
        find_powershell=lambda: PS51 if windows else "powershell",
    )


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    sm.clear_cache()
    monkeypatch.delenv("HERMES_SHELL_TYPE", raising=False)
    monkeypatch.setenv("HERMES_SHELL_TYPE", "auto")
    yield
    sm.clear_cache()


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    return tmp_path


@pytest.fixture
def host_without_git_bash(monkeypatch):
    """A Windows host whose only shell is PowerShell (no Git for Windows)."""
    probes = _probes(windows=True, bash=None, pwsh=PWSH7 or r"C:\Program Files\PowerShell\7\pwsh.exe")
    monkeypatch.setattr(sm, "default_probes", lambda: probes)
    sm.clear_cache()
    return probes


@pytest.fixture
def host_without_powershell(monkeypatch):
    """A POSIX host whose only shell is bash (no pwsh installed)."""
    probes = _probes(windows=False, bash=POSIX_BASH, pwsh=None)
    monkeypatch.setattr(sm, "default_probes", lambda: probes)
    sm.clear_cache()
    return probes


# --------------------------------------------------------------------------- #
# Validation: the schema argument itself
# --------------------------------------------------------------------------- #
def test_unknown_shell_mode_is_refused_with_the_valid_names(isolated_home):
    result = json.loads(
        terminal_tool("echo hi", shell="cmd", task_id="shell-mode-unknown")  # noqa: S604
    )
    assert result["error"]
    assert "bash" in result["error"] and "pwsh" in result["error"]
    assert result.get("exit_code") is None


def test_omitted_shell_resolves_to_a_runnable_mode():
    """No ``shell=`` is ``auto``: a mode this host can run, never None."""
    dual = len(sm.available_modes()) > 1
    plan = _plan_execution(
        "echo hi",
        task_id="t-default",
        timeout=None,
        background=False,
        _host_local=False,
    )
    assert plan.shell_mode in sm.MODES
    assert plan.shell_mode in sm.available_modes()
    assert (plan.shell_notice is not None) is dual


@pytest.mark.parametrize("value", [None, "", "   ", "auto", "AUTO"])
def test_auto_and_blank_are_all_the_same_request(value):
    plan = _plan_execution(
        "echo hi",
        task_id="t-auto",
        timeout=None,
        background=False,
        _host_local=False,
        shell=value,
    )
    omitted = _plan_execution(
        "echo hi",
        task_id="t-auto",
        timeout=None,
        background=False,
        _host_local=False,
    )
    assert plan.shell_mode == omitted.shell_mode
    assert plan.shell_notice == omitted.shell_notice


def test_shell_alias_resolves_to_its_mode():
    plan = _plan_execution(  # noqa: S604
        "echo hi",
        task_id="t-alias",
        timeout=None,
        background=False,
        _host_local=False,
        shell="Git-Bash",
    )
    assert plan.shell_mode == sm.MODE_BASH


# --------------------------------------------------------------------------- #
# Windows without Git Bash → bash mode is disabled, as an ERROR
# --------------------------------------------------------------------------- #
def test_bash_mode_without_git_bash_errors_and_runs_nothing(
    host_without_git_bash, isolated_home, tmp_path
):
    marker = tmp_path / "must-not-exist.txt"
    result = json.loads(
        terminal_tool(  # noqa: S604
            f"echo ran > {marker}",
            shell="bash",
            task_id="shell-mode-no-bash",
        )
    )
    assert result["error"]
    assert "Git Bash" in result["error"]
    assert "not available" in result["error"]
    assert not marker.exists()


def test_bash_mode_error_names_the_available_mode(host_without_git_bash):
    result = json.loads(
        terminal_tool("echo hi", shell="bash", task_id="shell-mode-hint")  # noqa: S604
    )
    assert result["error"]
    assert '"pwsh"' in result["error"]


def test_pwsh_mode_still_works_on_a_host_without_git_bash(
    host_without_git_bash, isolated_home
):
    if not PWSH7:
        pytest.skip("PowerShell 7 is not installed on this host")
    result = json.loads(
        terminal_tool(  # noqa: S604
            "Write-Output 'pwsh-ok'",
            shell="pwsh",
            task_id="shell-mode-pwsh-only",
        )
    )
    assert result.get("error") is None, result
    assert "pwsh-ok" in result["output"]


# --------------------------------------------------------------------------- #
# POSIX without PowerShell → pwsh mode is disabled, as an ERROR
# --------------------------------------------------------------------------- #
def test_pwsh_mode_without_powershell_errors(
    host_without_powershell, isolated_home, tmp_path
):
    marker = tmp_path / "must-not-exist-ps.txt"
    result = json.loads(
        terminal_tool(  # noqa: S604
            f"Write-Output 'ran' > {marker}",
            shell="pwsh",
            task_id="shell-mode-no-pwsh",
        )
    )
    assert result["error"]
    assert "PowerShell" in result["error"]
    assert '"bash"' in result["error"]
    assert not marker.exists()


@pytest.mark.platforms("posix")
def test_bash_mode_still_works_on_a_host_without_powershell(
    host_without_powershell, isolated_home
):
    result = json.loads(
        terminal_tool("echo bash-ok", shell="bash", task_id="shell-mode-bash-only")  # noqa: S604
    )
    assert result.get("error") is None, result
    assert "bash-ok" in result["output"]


# --------------------------------------------------------------------------- #
# Shell selection happens BEFORE approval & never relaxes security approval
# --------------------------------------------------------------------------- #
def test_unavailable_shell_rejects_before_approval_runs(
    host_without_powershell, isolated_home, monkeypatch
):
    """Shell resolution runs in _plan_execution before _run_approval_guards."""
    import tools.terminal_tool as tt

    approval_called = []
    monkeypatch.setattr(
        tt,
        "_run_approval_guards",
        lambda *args, **kwargs: (approval_called.append((args, kwargs)), tt._ApprovalVerdict())[1],
    )
    result = json.loads(
        terminal_tool("rm -rf /tmp/nonexistent-dir", shell="pwsh", task_id="shell-before-approval")  # noqa: S604
    )
    assert result["error"]
    assert "PowerShell" in result["error"]
    assert approval_called == []


def test_shell_mode_never_relaxes_approval_guards(
    host_without_powershell, isolated_home, monkeypatch
):
    """Explicit shell mode must still pass through _run_approval_guards before executing."""
    import tools.terminal_tool as tt

    seen: list[tuple[str, str]] = []

    def _block(command, env_type, config, *, force):
        seen.append((command, env_type))
        raise tt._Rejected(tt._error_json("blocked by approval", status="blocked"))

    monkeypatch.setattr(tt, "_run_approval_guards", _block)
    result = json.loads(
        terminal_tool("echo should-not-run", shell="bash", task_id="shell-keeps-approval")  # noqa: S604
    )
    assert result["status"] == "blocked"
    assert seen == [("echo should-not-run", "local")]


# --------------------------------------------------------------------------- #
# Backends other than the local one have no host shell to switch
# --------------------------------------------------------------------------- #
def test_shell_argument_is_refused_for_a_remote_backend(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    with pytest.raises(_Rejected) as excinfo:
        _plan_execution(  # noqa: S604
            "echo hi",
            task_id="t-ssh",
            timeout=None,
            background=False,
            _host_local=False,
            shell="bash",
        )
    assert "local" in json.loads(excinfo.value.result_json)["error"]


# --------------------------------------------------------------------------- #
# The mode reaches the environment (threading check, no real spawn)
# --------------------------------------------------------------------------- #
def test_run_foreground_hands_the_mode_to_the_local_environment():
    """``_run_foreground`` must pass shell_mode only for the local backend."""
    seen: dict = {}

    class _StubEnv:
        cwd = ""

        def execute(self, command, **kwargs):
            seen.update(kwargs)
            return {"output": "ok", "returncode": 0}

    plan = _plan_execution(  # noqa: S604
        "echo hi",
        task_id="t-thread",
        timeout=None,
        background=False,
        _host_local=False,
        shell="bash",
    )
    _run_foreground(
        "echo hi",
        _StubEnv(),
        plan,
        task_id="t-thread",
        session_id=None,
        session_key="s",
        cwd_key="s",
        workdir=None,
        approval_note=None,
        clear_interrupt=False,
        metered=False,
    )
    assert seen.get("shell_mode") == sm.MODE_BASH


def test_run_foreground_hands_the_auto_mode_when_not_requested():
    """``auto`` reaches the environment as the resolved mode, not as None."""
    seen: dict = {}

    class _StubEnv:
        cwd = ""

        def execute(self, command, **kwargs):
            seen.update(kwargs)
            return {"output": "ok", "returncode": 0}

    plan = _plan_execution(
        "Write-Output ('ps:' + (2+2))",
        task_id="t-thread-none",
        timeout=None,
        background=False,
        _host_local=False,
    )
    _run_foreground(
        "Write-Output ('ps:' + (2+2))",
        _StubEnv(),
        plan,
        task_id="t-thread-none",
        session_id=None,
        session_key="s",
        cwd_key="s",
        workdir=None,
        approval_note=None,
        clear_interrupt=False,
        metered=False,
    )
    assert seen.get("shell_mode") in sm.MODES
    if sm.MODE_PWSH in sm.available_modes():
        assert seen["shell_mode"] == sm.MODE_PWSH


# --------------------------------------------------------------------------- #
# The environment resolves per-call modes strictly
# --------------------------------------------------------------------------- #
def test_local_environment_raises_for_an_unavailable_override(monkeypatch):
    """A per-call mode the host cannot run must never degrade to the other shell."""
    from terminal_backends.local import LocalEnvironment

    env = LocalEnvironment(cwd="", timeout=30)
    try:
        probes = _probes(windows=False, bash=POSIX_BASH, pwsh=None)
        monkeypatch.setattr(sm, "default_probes", lambda: probes)
        sm.clear_cache()
        with pytest.raises(sm.ShellModeUnavailable):
            env.execute("echo hi", shell_mode="pwsh", timeout=30)
    finally:
        env.cleanup()


# --------------------------------------------------------------------------- #
# Background spawns honour the mode (argv contract across shells)
# --------------------------------------------------------------------------- #
def test_shell_for_spawn_without_a_mode_is_the_default():
    from terminal_backends.process_registry import _shell_for_spawn

    assert _shell_for_spawn(None) is None
    assert _shell_for_spawn(sm.MODE_AUTO) is None


def test_shell_for_spawn_resolves_a_mode_this_host_can_run():
    from terminal_backends.process_registry import _shell_for_spawn

    available = sm.available_modes()
    assert available, "every host has at least one shell"
    shell_type, path = _shell_for_spawn(available[0])
    assert path
    assert shell_type in ("bash", "pwsh", "powershell")


def test_windows_spawn_argv_git_bash_builds_bash_lc_and_invokes_bash_fix(monkeypatch):
    """Background Git Bash worker runs ``fix_bash_command`` and builds ``[bash, '-lc', ...]``."""
    import terminal_backends.process_registry_shell as prs

    seen: list[str] = []

    def _fake_fix(cmd: str):
        seen.append(cmd)
        return SimpleNamespace(command=cmd.replace("\\", "/"))

    monkeypatch.setattr(prs, "fix_bash_command", _fake_fix)
    session = SimpleNamespace(cwd=r"C:\work", command=r"echo hi > C:\Users\me\out.txt", systemd_unit="")
    argv = windows_spawn_argv(("bash", GIT_BASH), session, r"echo hi > C:\Users\me\out.txt")
    assert seen == [r"echo hi > C:\Users\me\out.txt"]
    assert argv[0] == GIT_BASH
    assert argv[1] == "-lc"
    assert "Users/me/out.txt" in argv[2]


@pytest.mark.platforms("windows")
def test_windows_spawn_argv_git_bash_rewrites_native_redirect_path():
    """Live Windows: background Git Bash worker gets bash_fix path rewriting."""
    session = SimpleNamespace(cwd=r"C:\work", command=r"echo hi > C:\Users\me\out.txt", systemd_unit="")
    argv = windows_spawn_argv(("bash", GIT_BASH), session, r"echo hi > C:\Users\me\out.txt")
    assert argv[0] == GIT_BASH
    assert argv[1] == "-lc"
    assert "Users/me/out.txt" in argv[2]


def test_windows_spawn_argv_powershell51_downlevels_ps7_operator():
    """Background PowerShell 5.1 worker down-levels PS7 ``&&``."""
    session = SimpleNamespace(cwd=r"C:\work", command="Write-Output a && Write-Output b", systemd_unit="")
    argv = windows_spawn_argv(("powershell", PS51), session, "Write-Output a && Write-Output b")
    assert argv[0] == PS51
    assert "-Command" in argv
    script = argv[-1]
    assert "&&" not in script


def test_windows_spawn_argv_pwsh7_preserves_ps7_operator():
    """Background PowerShell 7 worker keeps native PS7 ``&&`` untouched."""
    session = SimpleNamespace(cwd=r"C:\work", command="Write-Output a && Write-Output b", systemd_unit="")
    argv = windows_spawn_argv(("pwsh", PWSH7 or r"C:\Program Files\PowerShell\7\pwsh.exe"), session, "Write-Output a && Write-Output b")
    assert argv[0] == (PWSH7 or r"C:\Program Files\PowerShell\7\pwsh.exe")
    assert "-Command" in argv
    assert "&&" in argv[-1]


# --------------------------------------------------------------------------- #
# 1.0 persistent bash shell (export state) preserved
# --------------------------------------------------------------------------- #
@pytest.mark.platforms("posix")
def test_persistent_bash_export_state_preserved(isolated_home):
    """1.0 persistent bash shell keeps exported env across calls."""
    first = json.loads(terminal_tool("export HERMES_W1D_PERSIST=keep_me", task_id="shell-persist"))
    assert first.get("error") is None, first
    second = json.loads(terminal_tool("echo $HERMES_W1D_PERSIST", task_id="shell-persist"))
    assert second.get("error") is None, second
    assert "keep_me" in second["output"]


# --------------------------------------------------------------------------- #
# Both modes, one environment, real shells (host-native)
# --------------------------------------------------------------------------- #
def test_one_session_runs_bash_and_pwsh_when_both_installed(isolated_home):
    """``shell="bash"`` and ``shell="pwsh"`` reach DIFFERENT real shells in one session."""
    if sm.MODE_BASH not in sm.available_modes() or sm.MODE_PWSH not in sm.available_modes():
        pytest.skip("host lacks either bash or PowerShell")

    bash_result = json.loads(
        terminal_tool(  # noqa: S604
            'x=abc; echo "bash:${x:1}"',
            shell="bash",
            task_id="shell-mode-both",
        )
    )
    assert bash_result.get("error") is None, bash_result
    assert "bash:bc" in bash_result["output"], bash_result["output"]

    ps_result = json.loads(
        terminal_tool(  # noqa: S604
            "Write-Output ('ps:' + (2+2))",
            shell="pwsh",
            task_id="shell-mode-both",
        )
    )
    assert ps_result.get("error") is None, ps_result
    assert "ps:4" in ps_result["output"], ps_result["output"]

    default_result = json.loads(
        terminal_tool("echo default-ok", task_id="shell-mode-both")
    )
    assert default_result.get("error") is None, default_result
    assert "default-ok" in default_result["output"]


@pytest.mark.platforms("windows")
def test_bash_mode_always_applies_the_git_bash_command_fix(isolated_home):
    if sm.MODE_BASH not in sm.available_modes():
        pytest.skip("host has no Git Bash")
    result = json.loads(
        terminal_tool("echo abc | rev", shell="bash", task_id="shell-mode-bashfix")  # noqa: S604
    )
    assert result.get("error") is None, result
    assert "cba" in result["output"], result["output"]


@pytest.mark.platforms("windows")
def test_pwsh_mode_downlevels_ps7_syntax_for_windows_powershell(
    monkeypatch, isolated_home
):
    import terminal_backends.local as local_env

    probes = _probes(windows=True, bash=GIT_BASH, pwsh=None)
    monkeypatch.setattr(sm, "default_probes", lambda: probes)
    sm.clear_cache()
    if not os.path.isfile(PS51):
        pytest.skip("Windows PowerShell 5.1 is not installed")
    monkeypatch.setattr(local_env, "_find_powershell", lambda: PS51)

    result = json.loads(
        terminal_tool(  # noqa: S604
            "Write-Output 'one' && Write-Output 'two'",
            shell="pwsh",
            task_id="shell-mode-downlevel",
        )
    )
    assert result.get("error") is None, result
    assert "one" in result["output"] and "two" in result["output"], result["output"]
