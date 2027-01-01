"""Tests for the Windows MSYS-path normalization in ``LocalEnvironment``
(for the legacy bash shell type).

Background
----------
On Windows with the bash shell type, ``pwd -P`` inside bash emits paths
like ``/c/Users/NVIDIA``. ``subprocess.Popen(..., cwd=...)`` only accepts
native Windows paths (``C:\\Users\\NVIDIA``), and the validation done
by ``_resolve_safe_cwd`` was also checking the MSYS form against
``os.path.isdir``, which returns ``False`` on Windows. The combined
effect was a warning logged on every single terminal call:

    LocalEnvironment cwd '/c/Users/NVIDIA' is missing on disk;
    falling back to '/' so terminal commands keep working.

Platform gating
---------------
These tests used to fake Windows on Linux CI by patching
``local_mod._IS_WINDOWS`` (and sometimes ``os.path.isdir``) so an MSYS
path tested as "missing" exactly like on the real OS. That inverted the
thing under test: the bug was that ``os.path.isdir("/c/Users/x")`` is
False *on Windows*, and the fake had to recreate that condition by hand
on a host where the path semantics, the drive letters, the path
separator, and Git Bash itself are all absent.

So the Windows-behaviour tests are ``platforms("windows")`` and run on the
Windows CI job against a real Git Bash layout. The "no-op off Windows"
cases assert genuine POSIX behaviour and are ``platforms("linux")`` — on that
host ``_IS_WINDOWS`` is already False, so no patching is needed at all.
"""

import os
import shutil
import pytest
from unittest.mock import patch

import pytest

from tools.environments.base import BaseEnvironment
from tools.environments import local as local_mod
from tools.environments.local import LocalEnvironment, _bash_safe_path, _git_bash_bin_dirs, _make_run_env, _msys_to_windows_path, _resolve_safe_cwd, _sanitize_subprocess_env, _windows_to_msys_path, hermes_subprocess_env
from tools.environments.local_background import _quote_bash_path


# ---------------------------------------------------------------------------
# _msys_to_windows_path — pure-function unit tests
# ---------------------------------------------------------------------------

class TestMsysToWindowsPath:
    @pytest.mark.platforms("linux")
    def test_noop_on_non_windows(self):
        # On a non-Windows host the function must never rewrite the path
        # — POSIX-style paths are real paths there.
        assert _msys_to_windows_path("/c/Users/NVIDIA") == "/c/Users/NVIDIA"
        assert _msys_to_windows_path("/home/teknium") == "/home/teknium"

    @pytest.mark.platforms("windows")
    def test_translates_drive_path(self):
        assert _msys_to_windows_path("/c/Users/NVIDIA") == r"C:\Users\NVIDIA"
        assert _msys_to_windows_path("/d/Projects/foo bar") == r"D:\Projects\foo bar"


    def test_empty_string(self, monkeypatch):
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
        assert _msys_to_windows_path("") == ""


# ---------------------------------------------------------------------------
# _windows_to_msys_path — reverse translation for bash builtin cd
# ---------------------------------------------------------------------------

class TestWindowsToMsysPath:
    @pytest.mark.platforms("linux")
    def test_noop_on_non_windows(self):
        assert _windows_to_msys_path(r"C:\Users\NVIDIA") == r"C:\Users\NVIDIA"


    def test_does_not_translate_non_drive_path(self, monkeypatch):
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
        assert _windows_to_msys_path("/tmp/foo") == "/tmp/foo"
        assert _windows_to_msys_path(r"\\server\share") == r"\\server\share"


# ---------------------------------------------------------------------------
# _bash_safe_path / _quote_bash_path — shell-script interpolation
# ---------------------------------------------------------------------------

@pytest.mark.platforms("windows")
class TestBashSafePath:
    def test_native_windows_path_becomes_msys(self):
        assert _bash_safe_path(r"C:\Users\alice\notes.txt") == "/c/Users/alice/notes.txt"


    def test_quote_bash_path_quotes_mixed_windows_path(self, monkeypatch):
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
        quoted = _quote_bash_path(
            r"C:\Users\Alexander\AppData\Local\Temp\hermes-snap-abc.sh"
        )
        assert "/c/Users/Alexander/AppData/Local/Temp/hermes-snap-abc.sh" in quoted
        assert "\\" not in quoted


# ---------------------------------------------------------------------------
# _resolve_safe_cwd — Windows fast path
# ---------------------------------------------------------------------------

@pytest.mark.platforms("windows")
class TestResolveSafeCwdWindows:
    def test_msys_path_resolves_to_native_when_native_exists(
        self, monkeypatch, tmp_path,
    ):
        """The whole point of this fix: a bash ``/c/Users/x`` value
        should resolve to its native equivalent if that native dir exists,
        WITHOUT falling back to the temp dir.

        ``tmp_path`` is a real native directory on the Windows runner, so
        its MSYS spelling is a genuine round-trip rather than a stubbed
        translation.
        """
        native = str(tmp_path)
        msys = _windows_to_msys_path(native)
        assert msys != native, "expected a drive-letter path to translate"
        assert _resolve_safe_cwd(msys) == native


# ---------------------------------------------------------------------------
# End-to-end: _update_cwd via stdout marker
# ---------------------------------------------------------------------------

@pytest.mark.platforms("windows")
class TestUpdateCwdWindowsMsys:
    def test_marker_output_msys_path_stored_in_native_form(
        self, monkeypatch, tmp_path,
    ):
        """When bash writes ``/c/Users/x`` to the cwd marker file on
        Windows, ``_update_cwd`` must translate to native form before
        validating and storing — otherwise ``os.path.isdir`` rejects a
        perfectly real directory."""
        original = tmp_path / "starting"
        original.mkdir()

        with patch.object(
            LocalEnvironment, "init_session", autospec=True, return_value=None
        ):
            env = LocalEnvironment(cwd=str(original), timeout=10)
        # The MSYS-path translation only applies to the bash shell type
        # (powershell emits native Windows paths); this scenario is "bash wrote
        # an MSYS path", so force the bash shell type.
        env._shell_type = "bash"

        # Pretend bash wrote an MSYS path that maps to tmp_path/"next"
        new_dir = tmp_path / "next"
        new_dir.mkdir()
        marker = env._cwd_marker
        # The real MSYS spelling of a real native dir — what Git Bash
        # actually writes into the marker.
        msys_new = _windows_to_msys_path(str(new_dir))

        env._update_cwd(
            {
                "output": f"x\n{marker}{msys_new}{marker}\n",
                "returncode": 0,
            }
        )

        assert env.cwd == str(new_dir)


class TestPowerShellWrapperOutput:
    def test_object_output_survives_wrapper_exit(self, monkeypatch, tmp_path):
        """PowerShell object output must be formatted before wrapper ``exit``.

        Native PowerShell commands like ``Get-Location`` and ``Test-Path``
        write objects, not plain text.  If the wrapper immediately calls
        ``exit`` after ``Invoke-Expression``, non-interactive hosts can drop
        that formatted output and the terminal tool appears to return an
        empty result even though the command succeeded.
        """
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        if not shell:
            import pytest

            pytest.skip("PowerShell executable is not available")

        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
        monkeypatch.setattr(local_mod, "_resolve_shell", lambda: ("powershell", shell))

        # Generous timeout: this is the only test here that spawns a REAL
        # PowerShell subprocess. pwsh/powershell.exe cold-start can exceed 10s
        # on a loaded CI runner (8 parallel workers), which previously made
        # this test flaky with returncode 124 (timeout). The command itself is
        # trivial — we're asserting output formatting, not latency — so a large
        # ceiling removes the flake while still catching a genuinely hung shell.
        env = LocalEnvironment(cwd=str(tmp_path), timeout=60)
        try:
            result = env.execute(
                "Get-Location; Test-Path -LiteralPath .",
                timeout=60,
            )
        finally:
            env.cleanup()

        assert result["returncode"] == 0
        assert str(tmp_path) in result["output"]
        assert "True" in result["output"]
        assert env._cwd_marker not in result["output"]


# ---------------------------------------------------------------------------
# End-to-end: _extract_cwd_from_output rollback when marker is invalid
# ---------------------------------------------------------------------------

@pytest.mark.platforms("windows")
class TestExtractCwdFromOutputWindowsMsys:
    def test_stale_msys_marker_does_not_clobber_cwd(self, tmp_path):
        """When the cwd marker in stdout points at a non-existent path,
        ``LocalEnvironment._extract_cwd_from_output`` must roll back to
        the previous cwd instead of propagating a bad value."""
        original = tmp_path / "starting"
        original.mkdir()

        with patch.object(
            LocalEnvironment, "init_session", autospec=True, return_value=None
        ):
            env = LocalEnvironment(cwd=str(original), timeout=10)

        marker = env._cwd_marker
        gone = _windows_to_msys_path(str(tmp_path / "definitely-does-not-exist"))
        result = {
            "output": f"some command output\n{marker}{gone}{marker}\n",
            "returncode": 0,
        }

        env._extract_cwd_from_output(result)

        assert env.cwd == str(original)

    def test_valid_msys_marker_normalized_to_native(self, tmp_path):
        original = tmp_path / "starting"
        original.mkdir()
        new_dir = tmp_path / "next"
        new_dir.mkdir()

        with patch.object(
            LocalEnvironment, "init_session", autospec=True, return_value=None
        ):
            env = LocalEnvironment(cwd=str(original), timeout=10)
        # MSYS-path normalization only applies to the bash shell type.
        env._shell_type = "bash"

        marker = env._cwd_marker
        msys_new = _windows_to_msys_path(str(new_dir))
        result = {
            "output": f"x\n{marker}{msys_new}{marker}\n",
            "returncode": 0,
        }

        env._extract_cwd_from_output(result)

        assert env.cwd == str(new_dir)


# ---------------------------------------------------------------------------
# MSYS_NO_PATHCONV — native Windows command flags (#56700)
# ---------------------------------------------------------------------------

@pytest.mark.platforms("windows")
class TestWindowsMsysPathconvDefaults:
    """MSYS path conversion is decided per command, not globally.

    A slash-flag native-Windows command (``tasklist /FO CSV``, ``cmd /c ...``)
    gets ``MSYS_NO_PATHCONV=1`` / ``MSYS2_ARG_CONV_EXCL=*`` so ``/FO`` reaches the
    tool verbatim.  Every other command removes those opt-outs so Git Bash converts
    a POSIX path held in a shell variable to the native spelling Python/Node open.
    """

    def test_make_run_env_opts_out_only_for_slash_flag_commands(self, monkeypatch):
        monkeypatch.delenv("MSYS_NO_PATHCONV", raising=False)
        monkeypatch.delenv("MSYS2_ARG_CONV_EXCL", raising=False)
        native = _make_run_env({}, command="tasklist /FO CSV")
        assert native.get("MSYS_NO_PATHCONV") == "1"
        assert native.get("MSYS2_ARG_CONV_EXCL") == "*"
        normal = _make_run_env({}, command="python script.py /tmp/x")
        assert "MSYS_NO_PATHCONV" not in normal
        assert "MSYS2_ARG_CONV_EXCL" not in normal

    def test_inherited_opt_out_does_not_leak_to_a_normal_command(self, monkeypatch):
        monkeypatch.setenv("MSYS_NO_PATHCONV", "1")
        monkeypatch.setenv("MSYS2_ARG_CONV_EXCL", "*")
        normal = _make_run_env({}, command="python script.py")
        assert "MSYS_NO_PATHCONV" not in normal
        assert "MSYS2_ARG_CONV_EXCL" not in normal

    def test_sanitize_and_subprocess_env_no_longer_set_msys_opt_out_globally(self, monkeypatch):
        monkeypatch.delenv("MSYS_NO_PATHCONV", raising=False)
        monkeypatch.delenv("MSYS2_ARG_CONV_EXCL", raising=False)
        for env in (_sanitize_subprocess_env({}), hermes_subprocess_env()):
            assert "MSYS_NO_PATHCONV" not in env
            assert "MSYS2_ARG_CONV_EXCL" not in env

    def test_msys_decision_ignores_data_arguments(self):
        assert local_mod.needs_msys_no_pathconv("python -c \"print('tasklist')\"") is False
        assert local_mod.needs_msys_no_pathconv("echo tasklist /FO CSV") is False
        assert local_mod.needs_msys_no_pathconv("timeout 5 tasklist /FO CSV") is True


# ---------------------------------------------------------------------------
# Git Bash coreutils on PATH — non-login ``bash -c`` fallback (empty
# write_file error / terminal exit 127 when login bash is broken)
# ---------------------------------------------------------------------------

class TestGitBashCoreutilsOnPath:
    def _fake_isdir(self, existing):
        existing = {e.replace("\\", "/") for e in existing}
        return lambda p: p.replace("\\", "/") in existing

    @pytest.mark.platforms("windows")
    def test_derives_dirs_from_portablegit_layout(self, monkeypatch):
        """The PortableGit layout probe, run on the real OS.

        ``_find_bash`` and ``os.path.isdir`` are still stubbed — the point of
        this test is the *derivation* (which sibling dirs we compute from a
        bash path, and in what order), and hard-coding a fake tree keeps it
        independent of which Git flavour the runner happens to have installed.
        What is no longer faked is the host: the ``_IS_WINDOWS`` gate this
        function opens with is genuinely True here.
        """
        monkeypatch.setattr(local_mod, "_git_bash_bin_dirs_cache", None)
        monkeypatch.setattr(local_mod, "_find_bash", lambda: "/pg/bin/bash.exe")
        existing = {"/pg/mingw64/bin", "/pg/usr/bin", "/pg/bin"}
        monkeypatch.setattr(local_mod.os.path, "isdir", self._fake_isdir(existing))

        dirs = _git_bash_bin_dirs()

        # Compare separator-agnostically: the derivation uses os.path.join, so
        # on real Windows these come back with backslashes ("/pg\\usr\\bin").
        # The subject is WHICH dirs are derived and in what ORDER, not which
        # separator the host's os.path uses.
        norm = [d.replace("\\", "/") for d in dirs]

        # usr/bin is the load-bearing coreutils dir; mingw64 precedes it.
        assert "/pg/usr/bin" in norm
        assert norm.index("/pg/mingw64/bin") < norm.index("/pg/usr/bin")
        # Non-existent dirs (mingw32, usr/local/bin) are excluded.
        assert "/pg/mingw32/bin" not in dirs


    @pytest.mark.platforms("windows")
    def test_derives_ucrt64_dirs_from_portablegit_2_56_layout(self, monkeypatch):
        """Git for Windows 2.56 moved the MSYS2 tree from mingw64/ to ucrt64/."""
        monkeypatch.setattr(local_mod, "_git_bash_bin_dirs_cache", None)
        monkeypatch.setattr(local_mod, "_find_bash", lambda: "/pg/usr/bin/bash.exe")
        existing = {"/pg/ucrt64/bin", "/pg/usr/bin", "/pg/bin"}
        monkeypatch.setattr(local_mod.os.path, "isdir", self._fake_isdir(existing))

        norm = [d.replace("\\", "/") for d in _git_bash_bin_dirs()]

        assert norm.index("/pg/ucrt64/bin") < norm.index("/pg/usr/bin")

    @pytest.mark.platforms("linux")
    def test_empty_off_windows(self, monkeypatch):
        monkeypatch.setattr(local_mod, "_git_bash_bin_dirs_cache", None)
        assert _git_bash_bin_dirs() == []


    @pytest.mark.platforms("posix")
    def test_make_run_env_noop_on_posix(self, monkeypatch):
        monkeypatch.setattr(local_mod, "_git_bash_bin_dirs_cache", None)
        run_env = _make_run_env({"PATH": "/usr/bin:/bin"})
        # No Windows git dirs injected on POSIX.
        assert "mingw64" not in run_env["PATH"]


# ---------------------------------------------------------------------------
# Command wrapping — native Windows cwd must be Git Bash-friendly for cd
# ---------------------------------------------------------------------------

@pytest.mark.platforms("windows")
class TestWrapCommandWindowsNativeCwd:
    """[CN-fork] P-019/P-058 rewrite of the upstream Git-Bash msys-cwd tests.

    Upstream asserts ``_wrap_command`` converts a native ``C:\\Users\\x`` cwd to
    the Git-Bash ``/c/Users/x`` form for ``builtin cd``. The fork runs Windows
    PowerShell by default when git-bash is absent (P-016/P-019/P-058) — the
    contract here is: with no git-bash and no pwsh, the auto default resolves
    to PowerShell 5.1 and the wrapper must use the NATIVE Windows path verbatim
    (single-quoted for PowerShell), with no msys conversion.
    """

    def test_wrap_command_uses_native_cwd_for_set_location(self, monkeypatch):
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)

        with patch.object(
            LocalEnvironment, "init_session", autospec=True, return_value=None
        ), patch.object(
            local_mod, "_find_bash", side_effect=lambda **kw: None
        ), patch.object(
            local_mod, "_find_pwsh", return_value=None
        ):
            env = LocalEnvironment(cwd=r"C:\Users\liush", timeout=10)

        wrapped = env._wrap_command("pwd", r"C:\Users\liush")

        assert env._shell_type == "powershell"
        assert r"Set-Location -LiteralPath 'C:\Users\liush'" in wrapped
        assert "/c/Users/liush" not in wrapped

    def test_init_session_powershell_skips_bash_bootstrap(self, monkeypatch):
        """Windows init_session takes the PowerShell path (no snapshot
        bootstrap) and never spawns the bash bootstrap script."""
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)
        captured = {}
        def fake_run_bash(self, cmd_string, *, login=False, timeout=120, stdin_data=None):
            captured["script"] = cmd_string
            raise RuntimeError("bash path must not run on Windows (P-019)")
        monkeypatch.setattr(LocalEnvironment, "_run_bash", fake_run_bash)
        with patch.object(
            local_mod, "_find_bash", side_effect=lambda **kw: None
        ), patch.object(
            local_mod, "_find_pwsh", return_value=None
        ):
            env = LocalEnvironment(cwd=r"C:\Users\liush", timeout=10)
        assert env._shell_type == "powershell"
        assert captured == {}

    def test_init_session_bootstrap_rewrites_backslash_snapshot_paths(self, monkeypatch):
        captured = {}
        def fake_run_bash(self, cmd_string, *, login=False, timeout=120, stdin_data=None):
            captured.setdefault("script", cmd_string)  # bootstrap only; ignore the failure-path probe
            raise RuntimeError("stop after capturing bootstrap")
        monkeypatch.setattr(LocalEnvironment, "_run_bash", fake_run_bash)
        snap = r"C:\Users\Alexander\AppData\Local\Temp\hermes-snap-deadbeef.sh"
        with patch.object(LocalEnvironment, "__init__", lambda self, **kw: None):
            env = LocalEnvironment.__new__(LocalEnvironment)
            BaseEnvironment.__init__(
                env,
                cwd=r"C:\Users\Alexander\Documents",
                timeout=10,
            )
            env._snapshot_path = snap
            env._cwd_file = snap + ".cwd"
            env.init_session()
        script = captured["script"]
        assert "/c/Users/Alexander/AppData/Local/Temp/hermes-snap-deadbeef.sh" in script
        assert r"C:\Users\Alexander\AppData" not in script
    def test_wrap_command_uses_git_bash_cwd_when_bash_resolved(self, monkeypatch):
        """[CN-fork P-058] With git-bash present (auto default), the wrapper
        is the bash one and the cwd is msys-rewritten for ``builtin cd``."""
        monkeypatch.setattr(local_mod, "_IS_WINDOWS", True)

        with patch.object(
            LocalEnvironment, "init_session", autospec=True, return_value=None
        ), patch.object(
            local_mod, "_find_bash", side_effect=lambda **kw: r"C:\Program Files\Git\bin\bash.exe"
        ), patch.object(
            local_mod, "_find_pwsh", return_value=r"C:\Program Files\PowerShell\7\pwsh.exe"
        ):
            env = LocalEnvironment(cwd=r"C:\Users\liush", timeout=10)

        wrapped = env._wrap_command("pwd", r"C:\Users\liush")

        assert env._shell_type == "bash"
        # foreground bash wrapper cd's to the MSYS path; the point is it is the
        # BASH wrapper, not PowerShell's.
        assert "builtin cd -- " in wrapped and "/c/Users/liush" in wrapped
        assert "Set-Location" not in wrapped


def test_git_bash_dirs_stay_first_when_hermes_tools_move_behind_the_users(monkeypatch):
    """Git Bash's coreutils are store dirs too, but bash must find them before System32's."""
    import pm.install
    from tools.environments import local as local_mod

    bash_dir, node_dir, system32 = "/store/git/usr/bin", "/store/node", "/windows/system32"
    monkeypatch.setattr(pm.install, "_store_path_dirs", lambda: [bash_dir, node_dir])
    monkeypatch.setattr(local_mod, "_git_bash_bin_dirs", lambda: [bash_dir])
    path = os.pathsep.join([bash_dir, node_dir, system32])
    assert local_mod._user_tools_first(path).split(os.pathsep) == [bash_dir, system32, node_dir]
