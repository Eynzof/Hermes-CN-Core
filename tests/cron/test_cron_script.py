"""Tests for cron job script injection feature.

Tests cover:
- Script field in job creation / storage / update
- Script execution and output injection into prompts
- Error handling (missing script, timeout, non-zero exit)
- Path resolution (absolute, relative to HERMES_HOME/scripts/)
"""

import sys
import pytest
import orjson
import json
import os
import re
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

# Ensure project root is importable
sys.path.insert(0, str(Path(__file__).parent.parent.parent))


@pytest.fixture
def cron_env(tmp_path, monkeypatch):
    """Isolated cron environment with temp HERMES_HOME."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "cron").mkdir()
    (hermes_home / "cron" / "output").mkdir()
    (hermes_home / "scripts").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    # Clear cached module-level paths
    import cron.jobs as jobs_mod
    monkeypatch.setattr(jobs_mod, "HERMES_DIR", hermes_home)
    monkeypatch.setattr(jobs_mod, "CRON_DIR", hermes_home / "cron")
    monkeypatch.setattr(jobs_mod, "JOBS_FILE", hermes_home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs_mod, "OUTPUT_DIR", hermes_home / "cron" / "output")

    return hermes_home


class TestJobScriptField:
    """Test that the script field is stored and retrieved correctly."""

    def test_create_job_with_script(self, cron_env):
        from cron.jobs import create_job, get_job

        job = create_job(
            prompt="Analyze the data",
            schedule="every 30m",
            script="/path/to/monitor.py",
        )
        assert job["script"] == "/path/to/monitor.py"

        loaded = get_job(job["id"])
        assert loaded["script"] == "/path/to/monitor.py"


    def test_update_job_add_script(self, cron_env):
        from cron.jobs import create_job, update_job

        job = create_job(prompt="Hello", schedule="every 1h")
        assert job.get("script") is None

        updated = update_job(job["id"], {"script": "/new/script.py"})
        assert updated["script"] == "/new/script.py"


def test_cronjob_tool_rejects_stale_past_one_shot(cron_env, monkeypatch):
    from tools.cronjob_tools import cronjob

    now = datetime(2026, 3, 18, 4, 30, 0, tzinfo=UTC)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: now)
    stale = (now - timedelta(minutes=5)).isoformat()

    result = json.loads(cronjob(action="create", prompt="Too late", schedule=stale))

    assert result["success"] is False
    assert "past and cannot be scheduled" in result["error"]


class TestRunJobScript:
    """Test the _run_job_script() function."""

    def test_successful_script(self, cron_env):
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "test.py"
        script.write_text('print("hello from script")\n')

        success, output = _run_job_script(str(script))
        assert success is True
        assert output == "hello from script"

    @pytest.mark.platforms("posix")
    @pytest.mark.parametrize("make_interpreter, expected", [
        (lambda d: "python3", "absolute or ~-prefixed"),
        (lambda d: str(d / "missing" / "python3"), "not found"),
        (lambda d: str(d), "not a file"),
        (lambda d: (d / "python3").write_text("") or str(d / "python3"), "not executable"),
        (lambda d: "/bin/bash", "must be a Python executable"),
        (lambda d: (d / "python").symlink_to("/bin/bash") or str(d / "python"),
         "must be a Python executable"),
        (lambda d: (d / "pythonw").symlink_to(sys.executable) or str(d / "pythonw"),
         "must be a Python executable"),
    ], ids=["bare-name", "missing", "directory", "not-executable", "bash",
            "python-symlink-to-bash", "pythonw"])
    def test_configured_interpreter_is_refused_unless_a_python_path(
        self, cron_env, tmp_path, make_interpreter, expected
    ):
        """#70500: a bad job ``interpreter`` fails the run with a clear message instead of
        raising — and never runs a ``.py`` body under a non-Python image, which would let an
        unscanned script execute as shell."""
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "job.py"
        script.write_text('print("ran")\n')

        success, output = _run_job_script(str(script), interpreter=make_interpreter(tmp_path))
        assert success is False
        assert expected in output

    def test_script_stdout_non_utf8_decoded_lossily(self, cron_env):
        """A stray non-UTF-8 byte in script stdout must not fail the run (#105582).

        The POSIX decode path used text=True without errors= (i.e. errors='strict'), so a
        single bad byte raised UnicodeDecodeError in communicate() and the whole run failed
        with "Script execution failed: 'utf-8' codec can't decode ...", discarding the
        output. The Windows branch already decoded lossily (#45099).
        """
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "binary_stdout.py"
        script.write_text(
            "import sys\n"
            'sys.stdout.buffer.write(b"alert before \\x80 after\\n")\n'
        )

        success, output = _run_job_script(str(script))
        assert success is True
        assert "alert before" in output
        assert "\ufffd" in output

    def test_script_relative_path(self, cron_env):
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "relative.py"
        script.write_text('print("relative works")\n')

        success, output = _run_job_script("relative.py")
        assert success is True
        assert output == "relative works"

    def test_missing_script_names_the_profile_folder(self, cron_env):
        """Scripts resolve per profile (#4707); the runtime error must say so (#94821)."""
        from cron.scheduler_script import _run_job_script

        success, output = _run_job_script("copied-from-other-profile.py")
        assert success is False
        assert "Script not found" in output
        assert str(cron_env / "scripts") in output


    def test_script_subprocess_env_sanitized(self, cron_env, monkeypatch):
        """Cron scripts must not inherit Hermes provider env (SECURITY.md §2.3)."""
        from tools.environments.local_env_policy import _HERMES_PROVIDER_ENV_BLOCKLIST
        from cron.scheduler_script import _run_job_script

        # sorted() so the probed var is deterministic across runs
        # (frozenset iteration order varies with PYTHONHASHSEED).
        blocked_var = min(_HERMES_PROVIDER_ENV_BLOCKLIST)
        monkeypatch.setenv(blocked_var, "must_not_leak")

        script = cron_env / "scripts" / "env_probe.py"
        script.write_text(
            textwrap.dedent(
                f"""\
                import os
                key = {blocked_var!r}
                print("PRESENT" if os.environ.get(key) else "ABSENT")
                """
            )
        )

        success, output = _run_job_script("env_probe.py")
        assert success is True
        assert output == "ABSENT"

    @pytest.mark.platforms("windows")
    def test_windows_uv_venv_python_script_bypasses_launcher(self, cron_env, tmp_path, monkeypatch):
        # Windows-only: the fake ``sys.platform`` could not reproduce the
        # ``Scripts/python.exe`` launcher layout or the CREATE_NO_WINDOW
        # creationflags this branch exists for.
        from cron import scheduler as sched_mod
        from cron import scheduler_script as sched_script
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "probe.py"
        script.write_text('print("ok")\n')

        venv = tmp_path / "venv"
        venv_scripts = venv / "Scripts"
        site_packages = venv / "Lib" / "site-packages"
        base = tmp_path / "base"
        venv_scripts.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        base.mkdir()
        venv_python = venv_scripts / "python.exe"
        base_python = base / "python.exe"
        venv_python.write_text("", encoding="utf-8")
        base_python.write_text("", encoding="utf-8")
        (venv / "pyvenv.cfg").write_text(f"home = {base}\nuv = true\n", encoding="utf-8")

        captured = {}

        class FakeProc:
            def __init__(self, argv, **kwargs):
                captured["argv"] = argv
                captured["kwargs"] = kwargs
                self.returncode = 0

            def poll(self):
                return self.returncode

            def communicate(self, timeout=None):
                return ("ok\n", "")

            def wait(self, timeout=None):
                return self.returncode

        fake_run = FakeProc

        monkeypatch.setattr(sched_mod.sys, "executable", str(venv_python))
        monkeypatch.setattr(sched_script, "windows_hide_flags", lambda: 0x08000000)
        monkeypatch.setattr(sched_mod.subprocess, "Popen", fake_run)

        success, output = _run_job_script("probe.py")

        assert success is True
        assert output == "ok"
        # Overlay mode bootstraps with site.addsitedir() so .pth files
        # (editable installs) are processed — plain PYTHONPATH cannot do that.
        assert captured["argv"][0] == str(base_python)
        assert captured["argv"][1] == "-c"
        assert "site.addsitedir" in captured["argv"][2]
        m = re.search(r"site\.addsitedir\('([^']*)'\)", captured["argv"][2])
        assert m is not None
        assert Path(m.group(1)) == site_packages
        assert captured["argv"][3] == str(script.resolve())
        # The script runner always adds CREATE_NEW_PROCESS_GROUP on win32 so a
        # cancel can taskkill the whole tree; on POSIX the getattr default is
        # 0 and the flag set is exactly windows_hide_flags().
        expected_flags = sched_script.windows_hide_flags() | getattr(
            sched_mod.subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        assert captured["kwargs"]["creationflags"] == expected_flags
        env = captured["kwargs"]["env"]
        assert env["VIRTUAL_ENV"] == str(venv)
        assert str(site_packages) in env["PYTHONPATH"]

    def test_bootstrap_argv_makes_pth_editable_installs_importable(self, cron_env, tmp_path):
        """The bootstrap must process .pth files — the whole reason the
        overlay mode exists is that PYTHONPATH alone cannot (editable
        installs would raise ModuleNotFoundError in cron scripts)."""

        from cron.scheduler_script import _windows_cron_bootstrap_argv

        venv = tmp_path / "venv"
        site_packages = venv / "Lib" / "site-packages"
        site_packages.mkdir(parents=True)
        # Simulate `pip install -e`: a .pth file pointing at a source dir.
        editable_src = tmp_path / "editable_pkg"
        editable_src.mkdir()
        (editable_src / "mypkg.py").write_text("VALUE = 42\n", encoding="utf-8")
        (site_packages / "editable.pth").write_text(
            str(editable_src) + "\n", encoding="utf-8"
        )

        script = cron_env / "scripts" / "probe.py"
        script.write_text("import mypkg; print(mypkg.VALUE)\n", encoding="utf-8")

        argv = _windows_cron_bootstrap_argv(
            sys.executable, {"VIRTUAL_ENV": str(venv)}, str(script)
        )
        # Run the bootstrap with the current interpreter (stands in for the
        # base python.exe on Windows; the semantics are interpreter-agnostic).
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "42"

    def test_bootstrap_keeps_script_directory_on_sys_path(self, cron_env, tmp_path):
        """`python script.py` puts the script's directory on sys.path, so a
        script may import a sibling module. The bootstrap must preserve that
        (runpy.run_path alone does not add it)."""

        from cron.scheduler_script import _windows_cron_bootstrap_argv

        venv = tmp_path / "venv"
        site_packages = venv / "Lib" / "site-packages"
        site_packages.mkdir(parents=True)

        (cron_env / "scripts" / "sibling_helper.py").write_text(
            "GREETING = 'sibling ok'\n", encoding="utf-8"
        )
        script = cron_env / "scripts" / "probe.py"
        script.write_text(
            "import sibling_helper; print(sibling_helper.GREETING)\n",
            encoding="utf-8",
        )

        argv = _windows_cron_bootstrap_argv(
            sys.executable, {"VIRTUAL_ENV": str(venv)}, str(script)
        )
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "sibling ok"

    def test_bootstrap_argv_falls_back_without_site_packages(self, cron_env, tmp_path):
        """Unresolvable venv layout must not break the run — fall back to a
        plain invocation (pre-existing PYTHONPATH behaviour)."""
        from cron.scheduler_script import _windows_cron_bootstrap_argv

        script = cron_env / "scripts" / "probe.py"
        script.write_text('print("ok")\n', encoding="utf-8")

        argv = _windows_cron_bootstrap_argv(
            sys.executable, {"VIRTUAL_ENV": str(tmp_path / "missing")}, str(script)
        )
        assert argv == [sys.executable, str(script)]

    @pytest.mark.platforms("posix")
    def test_posix_managed_store_script_runs_on_venv_with_live_checkout(
        self, cron_env, tmp_path, monkeypatch
    ):
        """#123044/#123440: on a POSIX managed-store install a cron ``.py`` script imports the
        selected venv's packages, resolves Hermes from the LIVE checkout ahead of the venv's
        workspace snapshot, keeps ``python script.py`` path and ``__main__`` semantics, and
        leaves no ``PYTHONPATH`` for its own children to inherit."""
        from cron import scheduler_script
        from pm.environments import site_packages

        venv = tmp_path / "selected-venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(sys.executable)
        (venv / "pyvenv.cfg").write_text(
            f"home = {Path(sys.base_prefix) / 'bin'}\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )
        deps = site_packages(venv)
        deps.mkdir(parents=True)
        (deps / "probe_pkg.py").write_text("VALUE = 42\n", encoding="utf-8")
        snapshot = tmp_path / "workspace-snapshot"
        snapshot.mkdir()
        (snapshot / "hermes_constants.py").write_text("STALE = True\n", encoding="utf-8")
        (deps / "snapshot.pth").write_text(f"{snapshot}\n", encoding="utf-8")

        monkeypatch.setattr(
            "hermes_cli._launchers.resolve_store_python", lambda repo: Path(sys.executable)
        )
        monkeypatch.setattr("pm.environments.selected_venv", lambda repo: venv)
        monkeypatch.delenv("PYTHONPATH", raising=False)

        script = cron_env / "scripts" / "probe.py"
        script.write_text(
            "import atexit, os, pickle, sys, probe_pkg, hermes_constants\n"
            "class Probe: pass\n"
            "atexit.register(lambda: print('pickled', bool(pickle.dumps(Probe()))))\n"
            "print(probe_pkg.VALUE)\n"
            "print(hermes_constants.__file__)\n"
            "print(sys.path[0])\n"
            "print('PYTHONPATH=' + (os.environ.get('PYTHONPATH') or ''))\n",
            encoding="utf-8",
        )

        success, output = scheduler_script._run_job_script("probe.py")
        assert success is True, output
        value, constants_file, path0, pythonpath, pickled = output.splitlines()
        assert value == "42"
        repo = Path(scheduler_script.__file__).resolve().parents[1]
        assert Path(constants_file).resolve() == repo / "hermes_constants.py"
        assert Path(path0).resolve() == script.parent.resolve()
        assert pythonpath == "PYTHONPATH="
        assert pickled == "pickled True"  # __main__ outlives the body, as in a plain run

    @pytest.mark.platforms("posix")
    @pytest.mark.parametrize("broken", ["selection_raises", "interpreter_missing"])
    def test_posix_unusable_store_selection_fails_the_run_not_the_tick(
        self, cron_env, tmp_path, monkeypatch, broken
    ):
        """An unusable PM selection (broken record, or a venv whose interpreter is gone) is
        reported as a failed run naming the cause: never a silent run on the bare store Python,
        and never an exception escaping ``_run_job_script`` to strand the execution row."""
        from cron.scheduler_script import _run_job_script

        def _broken(repo):
            raise RuntimeError("dependency environment is missing or outside this install")

        monkeypatch.setattr(
            "hermes_cli._launchers.resolve_store_python", lambda repo: Path(sys.executable)
        )
        monkeypatch.setattr(
            "pm.environments.selected_venv",
            _broken if broken == "selection_raises" else (lambda repo: tmp_path / "gone-venv"),
        )
        (cron_env / "scripts" / "probe.py").write_text('print("ok")\n', encoding="utf-8")

        success, output = _run_job_script("probe.py")
        assert success is False
        assert "dependency environment" in output

    def test_emoji_stdout_round_trips_through_script_capture(self, cron_env):
        """Emoji in script stdout must reach the caller intact (#42384).

        On Windows the fix is the utf-8 + errors='replace' popen kwargs
        (asserted above); on POSIX the UTF-8 locale default must already
        carry emoji through. Either way the delivery content is the real
        text, never an exception.
        """
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "emoji.py"
        script.write_text(
            'import sys\n'
            'sys.stdout.buffer.write("backup done \\N{PARTY POPPER} 日次".encode("utf-8"))\n',
            encoding="utf-8",
        )

        success, output = _run_job_script("emoji.py")

        assert success is True
        assert "backup done 🎉 日次" == output


    def test_script_json_output(self, cron_env):
        """Scripts can output structured JSON for the LLM to parse."""
        from cron.scheduler import _run_job_script

        script = cron_env / "scripts" / "json_out.py"
        script.write_text(textwrap.dedent("""\
            import json
            data = {"new_prs": [{"number": 42, "title": "Fix bug"}]}
            print(json.dumps(data, indent=2))
        """))

        success, output = _run_job_script(str(script))
        assert success is True
        parsed = orjson.loads(output)
        assert parsed["new_prs"][0]["number"] == 42


class TestRunJobScriptFrozenRuntime:
    """PyInstaller-frozen CN portable runtime: ``sys.executable`` is the CLI.

    Regression for the reported no_agent cron bug ("invalid choice:
    'whitecat_inspect.py'"): the CN portable runtime ships as a
    PyInstaller-frozen binary (``hermes-agent-cn-runtime-*.exe``) with no
    standalone ``python.exe``. Inside it ``sys.executable`` IS the Hermes CLI
    itself, so ``_run_job_script`` must NOT spawn ``sys.executable`` with the
    script path — that would run ``hermes <script>.py`` and make argparse
    reject the script path as an invalid subcommand. The script must instead
    run through the internal CLI worker in an isolated process.
    """

    @pytest.fixture
    def frozen_runtime(self, monkeypatch, tmp_path):
        from cron import scheduler as sched_mod

        # Exercise the real hidden CLI parser/handler with a source Python.
        # The OS and interpreter remain real, including process termination.
        launcher = tmp_path / "worker.py"
        launcher.write_text(
            "import argparse, sys\n"
            f"sys.path.insert(0, {str(Path(sched_mod.__file__).resolve().parents[1])!r})\n"
            "from hermes_cli.main import _register_internal_worker_subcommands\n"
            "parser = argparse.ArgumentParser()\n"
            "_register_internal_worker_subcommands(parser.add_subparsers())\n"
            "args = parser.parse_args()\n"
            "args.func(args)\n",
            encoding="utf-8",
        )
        from tools import runtime_compat

        def worker_argv(*args):
            assert args[0] == "__run-script"
            return [sys.executable, str(launcher), *args]

        monkeypatch.setattr(runtime_compat, "is_frozen_runtime", lambda: True)
        monkeypatch.setattr(runtime_compat, "hermes_cli_argv", worker_argv)
        return sched_mod

    def test_frozen_runtime_py_script_uses_worker_without_changing_parent(
        self, cron_env, frozen_runtime, monkeypatch
    ):
        """The worker captures output without replacing the gateway's streams."""
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "whitecat_inspect.py"
        script.write_text(
            textwrap.dedent(
                """\
                import sys
                print(f"argv0={sys.argv[0]!r}")
                print("RAM 91% on host")
                """
            ),
            encoding="utf-8",
        )

        parent_argv, parent_stdout, parent_stderr = sys.argv, sys.stdout, sys.stderr
        success, output = _run_job_script("whitecat_inspect.py")

        assert success is True
        assert "RAM 91% on host" in output
        # sys.argv behaves like `python script.py` (argv[0] is the script).
        assert "argv0=" in output
        assert "whitecat_inspect.py" in output
        assert sys.argv is parent_argv
        assert sys.stdout is parent_stdout
        assert sys.stderr is parent_stderr

    def test_frozen_runtime_no_agent_job_runs_py_script(
        self, cron_env, frozen_runtime, monkeypatch
    ):
        """End-to-end: a no_agent cron job with a .py script succeeds and its
        stdout is delivered verbatim (the user-reported scenario)."""
        from cron.jobs import create_job
        from cron.scheduler import run_job

        script = cron_env / "scripts" / "whitecat_inspect.py"
        script.write_text('print("RAM 91% on host")\n', encoding="utf-8")
        job = create_job(
            prompt=None,
            schedule="every 5m",
            script="whitecat_inspect.py",
            no_agent=True,
            deliver="local",
        )

        success, doc, final_response, error = run_job(job)

        assert success is True
        assert error is None
        assert "RAM 91% on host" in final_response
        assert "RAM 91% on host" in doc

    def test_frozen_runtime_script_nonzero_exit_fails(self, cron_env, frozen_runtime):
        """sys.exit(nonzero) + stderr -> failure with the same error shape as
        the subprocess path."""
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "broken.py"
        script.write_text(
            textwrap.dedent(
                """\
                import sys
                print("partial")
                print("oops", file=sys.stderr)
                sys.exit(3)
                """
            ),
            encoding="utf-8",
        )

        success, output = _run_job_script("broken.py")

        assert success is False
        assert "exited with code 3" in output
        assert "oops" in output
        assert "partial" in output

    def test_frozen_runtime_script_sys_exit_zero_succeeds(self, cron_env, frozen_runtime):
        """sys.exit(0) is a clean success, like the subprocess path."""
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "clean_exit.py"
        script.write_text('import sys\nprint("clean")\nsys.exit(0)\n', encoding="utf-8")

        success, output = _run_job_script("clean_exit.py")

        assert success is True
        assert output == "clean"

    def test_frozen_runtime_script_timeout(self, cron_env, frozen_runtime, monkeypatch):
        """Timeout kills the script process instead of leaving a live thread."""
        from cron import scheduler as sched_mod
        from cron.scheduler_script import _run_job_script

        monkeypatch.setattr(sched_mod, "_SCRIPT_TIMEOUT", 1)
        script = cron_env / "scripts" / "slow.py"
        pid_file = cron_env / "script.pid"
        script.write_text(
            "import os, time\nfrom pathlib import Path\n"
            f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )

        success, output = _run_job_script("slow.py")

        assert success is False
        assert "timed out" in output.lower()
        import psutil

        from tests.waiting import wait_until

        # The kill lands asynchronously on Windows; poll rather than assume.
        wait_until(
            lambda: not psutil.pid_exists(int(pid_file.read_text(encoding="utf-8"))),
            what="the timed-out script process to exit",
            timeout=5.0,
        )

    def test_frozen_runtime_workdir_and_sibling_import(self, cron_env, frozen_runtime):
        from cron.scheduler_script import _run_job_script

        (cron_env / "scripts" / "sibling.py").write_text(
            'VALUE = "sibling-loaded"\n', encoding="utf-8"
        )
        (cron_env / "scripts" / "cwd.py").write_text(
            'import os, sibling\nprint(sibling.VALUE)\nprint(os.getcwd())\n', encoding="utf-8"
        )

        success, output = _run_job_script("cwd.py", workdir=str(cron_env))

        assert success is True
        assert output.splitlines() == ["sibling-loaded", str(cron_env)]


class TestBuildJobPromptWithScript:
    """Test that script output is injected into the prompt."""

    def test_script_output_injected(self, cron_env):
        from cron.scheduler import _build_job_prompt

        script = cron_env / "scripts" / "data.py"
        script.write_text('print("new PR: #123 fix typo")\n')

        job = {
            "prompt": "Report any notable changes.",
            "script": str(script),
        }
        prompt = _build_job_prompt(job)
        assert "## Script Output" in prompt
        assert "new PR: #123 fix typo" in prompt
        assert "Report any notable changes." in prompt

    def test_script_error_injected(self, cron_env):
        from cron.scheduler import _build_job_prompt

        job = {
            "prompt": "Report status.",
            "script": "nonexistent_monitor.py",
        }
        prompt = _build_job_prompt(job)
        assert "## Script Error" in prompt
        assert "not found" in prompt.lower()
        assert "Report status." in prompt

    def test_no_script_unchanged(self, cron_env):
        from cron.scheduler import _build_job_prompt

        job = {"prompt": "Simple job."}
        prompt = _build_job_prompt(job)
        assert "## Script Output" not in prompt
        assert "Simple job." in prompt


class TestCronjobToolScript:
    """Test the cronjob tool's script parameter."""

    def test_create_with_script(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        # The API boundary refuses a script that isn't on disk yet (upstream contract,
        # tools/cronjob_job_args.py::_validate_cron_script_path).
        (cron_env / "scripts" / "monitor.py").write_text("print('hi')\n")
        result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="monitor.py",
        ))
        assert result["success"] is True
        assert result["job"]["script"] == "monitor.py"

    def test_update_script(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        (cron_env / "scripts" / "new_script.py").write_text("print('hi')\n")
        create_result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
        ))
        job_id = create_result["job_id"]

        update_result = orjson.loads(cronjob(
            action="update",
            job_id=job_id,
            script="new_script.py",
        ))
        assert update_result["success"] is True
        assert update_result["job"]["script"] == "new_script.py"

    def test_clear_script(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        (cron_env / "scripts" / "some_script.py").write_text("print('hi')\n")
        create_result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="some_script.py",
        ))
        job_id = create_result["job_id"]

        update_result = orjson.loads(cronjob(
            action="update",
            job_id=job_id,
            script="",
        ))
        assert update_result["success"] is True
        assert "script" not in update_result["job"]

    def test_list_shows_script(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        (cron_env / "scripts" / "data_collector.py").write_text("print('hi')\n")
        cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="data_collector.py",
        )

        list_result = orjson.loads(cronjob(action="list"))
        assert list_result["success"] is True
        assert len(list_result["jobs"]) == 1
        assert list_result["jobs"][0]["script"] == "data_collector.py"


class TestScriptPathContainment:
    """Regression tests for path containment bypass in _run_job_script().

    Prior to the fix, absolute paths and ~-prefixed paths bypassed the
    scripts_dir containment check entirely, allowing arbitrary script
    execution through the cron system.
    """

    def test_absolute_path_outside_scripts_dir_blocked(self, cron_env):
        """Absolute paths outside ~/.hermes/scripts/ must be rejected."""
        from cron.scheduler_script import _run_job_script

        # Create a script outside the scripts dir
        outside_script = cron_env / "outside.py"
        outside_script.write_text('print("should not run")\n')

        success, output = _run_job_script(str(outside_script))
        assert success is False
        assert "blocked" in output.lower() or "outside" in output.lower()


    def test_tilde_path_blocked(self, cron_env):
        """~ prefixed paths must be rejected (expanduser bypasses check)."""
        from cron.scheduler_script import _run_job_script

        success, output = _run_job_script("~/evil.py")
        assert success is False
        assert "blocked" in output.lower() or "outside" in output.lower()

    def test_tilde_traversal_blocked(self, cron_env):
        """~/../../../tmp/evil.py must be rejected."""
        from cron.scheduler_script import _run_job_script

        success, output = _run_job_script("~/../../../tmp/evil.py")
        assert success is False
        assert "blocked" in output.lower() or "outside" in output.lower()

    def test_relative_traversal_still_blocked(self, cron_env):
        """../../etc/passwd style traversal must still be blocked."""
        from cron.scheduler_script import _run_job_script

        success, output = _run_job_script("../../etc/passwd")
        assert success is False
        assert "blocked" in output.lower() or "outside" in output.lower()

    def test_relative_path_inside_scripts_dir_allowed(self, cron_env):
        """Relative paths within the scripts dir should still work."""
        from cron.scheduler_script import _run_job_script

        script = cron_env / "scripts" / "good.py"
        script.write_text('print("ok")\n')

        success, output = _run_job_script("good.py")
        assert success is True
        assert output == "ok"

    def test_subdirectory_inside_scripts_dir_allowed(self, cron_env):
        """Relative paths to subdirectories within scripts/ should work."""
        from cron.scheduler_script import _run_job_script

        subdir = cron_env / "scripts" / "monitors"
        subdir.mkdir()
        script = subdir / "check.py"
        script.write_text('print("sub ok")\n')

        success, output = _run_job_script("monitors/check.py")
        assert success is True
        assert output == "sub ok"


    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Symlinks require elevated privileges on Windows",
    )
    def test_symlink_escape_blocked(self, cron_env, tmp_path):
        """Symlinks pointing outside scripts/ must be rejected."""
        from cron.scheduler_script import _run_job_script

        # Create a script outside the scripts dir
        outside = tmp_path / "outside_evil.py"
        outside.write_text('print("escaped")\n')

        # Create a symlink inside scripts/ pointing outside
        link = cron_env / "scripts" / "sneaky.py"
        link.symlink_to(outside)

        success, output = _run_job_script("sneaky.py")
        assert success is False
        assert "blocked" in output.lower() or "outside" in output.lower()


class TestCronjobToolScriptValidation:
    """Test API-boundary validation of cron script paths in cronjob_tools."""

    def test_create_with_absolute_script_rejected(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="/home/user/evil.py",
        ))
        assert result["success"] is False
        assert "relative" in result["error"].lower() or "absolute" in result["error"].lower()

    def test_create_with_tilde_script_rejected(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="~/monitor.py",
        ))
        assert result["success"] is False
        assert "relative" in result["error"].lower() or "absolute" in result["error"].lower()

    def test_create_with_traversal_script_rejected(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="../../etc/passwd",
        ))
        assert result["success"] is False
        assert "escapes" in result["error"].lower() or "traversal" in result["error"].lower()

    def test_create_with_relative_script_allowed(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        (cron_env / "scripts" / "monitor.py").write_text("print('hi')\n")
        result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="monitor.py",
        ))
        assert result["success"] is True
        assert result["job"]["script"] == "monitor.py"

    def test_update_with_absolute_script_rejected(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        create_result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
        ))
        job_id = create_result["job_id"]

        update_result = orjson.loads(cronjob(
            action="update",
            job_id=job_id,
            script="/tmp/evil.py",
        ))
        assert update_result["success"] is False
        assert "relative" in update_result["error"].lower() or "absolute" in update_result["error"].lower()

    def test_update_clear_script_allowed(self, cron_env, monkeypatch):
        """Clearing a script (empty string) should always be permitted."""
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        (cron_env / "scripts" / "monitor.py").write_text("print('hi')\n")
        create_result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="monitor.py",
        ))
        job_id = create_result["job_id"]

        update_result = orjson.loads(cronjob(
            action="update",
            job_id=job_id,
            script="",
        ))
        assert update_result["success"] is True
        assert "script" not in update_result["job"]

    def test_windows_absolute_path_rejected(self, cron_env, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        from tools.cronjob_tools import cronjob

        result = orjson.loads(cronjob(
            action="create",
            schedule="every 1h",
            prompt="Monitor things",
            script="C:\\Users\\evil\\script.py",
        ))
        assert result["success"] is False


class TestRunJobEnvVarCleanup:
    """Test that run_job() env vars are cleaned up even on early failure."""

    def test_env_vars_cleaned_on_early_error(self, cron_env, monkeypatch):
        """Origin env vars must be cleaned up even if run_job fails early."""
        # Ensure env vars are clean before test
        for key in (
            "HERMES_SESSION_PLATFORM",
            "HERMES_SESSION_CHAT_ID",
            "HERMES_SESSION_CHAT_NAME",
        ):
            monkeypatch.delenv(key, raising=False)

        # Build a job with origin info that will fail during execution
        # (no valid model, no API key — will raise inside try block)
        job = {
            "id": "test-envleak",
            "name": "env-leak-test",
            "prompt": "test",
            "schedule_display": "every 1h",
            "origin": {
                "platform": "telegram",
                "chat_id": "12345",
                "chat_name": "Test Chat",
            },
        }

        from cron.scheduler import run_job

        # Expect it to fail (no model/API key), but env vars must be cleaned
        try:
            run_job(job)
        except Exception:
            pass

        # Verify env vars were cleaned up by the finally block
        assert os.environ.get("HERMES_SESSION_PLATFORM") is None
        assert os.environ.get("HERMES_SESSION_CHAT_ID") is None
        assert os.environ.get("HERMES_SESSION_CHAT_NAME") is None


class TestScriptTimeoutTreeKill:
    """Phase 4a (#85125): a script timeout must leave zero living descendants."""

    @staticmethod
    def _stub_kills(monkeypatch, tree_kill_result):
        """Record both OS-signalling paths instead of sending real signals."""
        from agent import deadline
        from cron import scheduler_script as sched_script

        tree_kill_calls, fallback_calls = [], []
        monkeypatch.setattr(
            deadline, "kill_process_tree",
            lambda pid: tree_kill_calls.append(pid) or tree_kill_result,
        )
        monkeypatch.setattr(sched_script, "_terminate_cron_script_process", fallback_calls.append)
        return tree_kill_calls, fallback_calls

    def test_unified_tree_kill_failure_falls_back(self, monkeypatch):
        """A tree-kill that signals nothing must not leave the timed-out script
        running: the process-group termination still runs."""
        from cron import scheduler_script as sched_script

        proc = SimpleNamespace(pid=12345, poll=lambda: None)
        tree_kill_calls, fallback_calls = self._stub_kills(monkeypatch, False)

        sched_script._terminate_cron_script_tree(cast("subprocess.Popen", proc))

        assert tree_kill_calls == [12345]
        assert fallback_calls == [proc]

    def test_invalid_pid_never_reaches_unified_tree_kill(self, monkeypatch):
        """pid 0 must never reach kill_process_tree: on POSIX its final
        ``os.kill(0, SIGKILL)`` signals the scheduler's own process group."""
        from cron import scheduler_script as sched_script

        proc = SimpleNamespace(pid=0, poll=lambda: None)
        tree_kill_calls, fallback_calls = self._stub_kills(monkeypatch, True)

        sched_script._terminate_cron_script_tree(cast("subprocess.Popen", proc))

        assert tree_kill_calls == []
        assert fallback_calls == [proc]

    def test_already_exited_proc_is_left_alone(self, monkeypatch):
        """A script that finished right at the deadline is already reaped: its
        pid may be recycled, so neither kill path may signal it."""
        from cron import scheduler_script as sched_script

        proc = SimpleNamespace(pid=12345, poll=lambda: 0)
        tree_kill_calls, fallback_calls = self._stub_kills(monkeypatch, True)

        sched_script._terminate_cron_script_tree(cast("subprocess.Popen", proc))

        assert tree_kill_calls == []
        assert fallback_calls == []

    def test_cancel_path_also_tree_kills(self, monkeypatch, cron_env):
        """The ownership-lost/cancel kill site is the timeout site's sibling:
        it must go through the same tree-kill (#71148 class)."""
        from cron import scheduler_script as sched_script

        tree_calls = []

        def _record_and_kill(proc):
            # Record the routing, then really kill so _drain_script_pipes
            # reaps instantly instead of waiting out its 5s communicate().
            tree_calls.append(proc.pid)
            proc.kill()

        monkeypatch.setattr(sched_script, "_terminate_cron_script_tree", _record_and_kill)

        class _Cancelled:
            def is_set(self):
                return True

            def set(self):
                pass

        scripts_dir = cron_env / "scripts"
        (scripts_dir / "long.py").write_text(
            "import time; time.sleep(30)\n", encoding="utf-8"
        )
        ok, out = sched_script._run_job_script(
            str(scripts_dir / "long.py"),
            workdir=str(cron_env),
            cancel_event=_Cancelled(),
        )
        assert not ok
        assert "ownership was lost" in out
        assert len(tree_calls) == 1

    @pytest.mark.live_system_guard_bypass
    def test_timeout_leaves_no_setsid_grandchild(self, cron_env, monkeypatch):
        """The script spawns a grandchild in its OWN session (start_new_session).
        killpg alone cannot reach it; agent.deadline.kill_process_tree must —
        after the timeout the grandchild must no longer be running."""
        import time

        psutil = pytest.importorskip(
            "psutil",
            reason="kill_process_tree needs psutil to reach own-session descendants",
        )

        from cron import scheduler as sched
        from cron import scheduler_script as sched_script

        def is_live(pid):
            try:
                process = psutil.Process(pid)
                # 'dead' = mid-reap (exited); see test_script_termination_reaps_descendants.
                return process.is_running() and process.status() not in (
                    psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                return False

        scripts_dir = cron_env / "scripts"
        pid_file = cron_env / "grandchild.pid"
        (scripts_dir / "spawner.py").write_text(
            "import subprocess, sys, time\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(30)'],\n"
            "    start_new_session=True,\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("HERMES_CRON_SCRIPT_TIMEOUT", "2")
        monkeypatch.setattr(sched, "_SCRIPT_TIMEOUT", sched._DEFAULT_SCRIPT_TIMEOUT)

        ok, out = sched_script._run_job_script(
            str(scripts_dir / "spawner.py"), workdir=str(cron_env)
        )
        assert not ok and out.startswith("Script timed out after 2s:"), (
            f"expected the timeout path, got success={ok}, output={out!r}"
        )

        deadline = time.monotonic() + 5
        gpid = None
        while time.monotonic() < deadline and gpid is None:
            try:
                gpid = int(pid_file.read_text().strip())
            except (FileNotFoundError, ValueError):
                time.sleep(0.05)
        assert gpid is not None, "spawner never wrote the grandchild pid"

        try:
            deadline = time.monotonic() + 5
            while is_live(gpid) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not is_live(gpid), (
                f"grandchild pid {gpid} survived the script timeout — the "
                "timeout path orphaned an own-session descendant"
            )
        finally:
            if is_live(gpid):
                try:
                    psutil.Process(gpid).kill()
                except psutil.NoSuchProcess:
                    pass
