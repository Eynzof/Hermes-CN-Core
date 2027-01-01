"""[CN-fork] P-119: the frozen runtime must never read a Python interpreter command line as CLI arguments."""
from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from hermes_cli import _frozen_entry

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def run(monkeypatch):
    ran = []
    monkeypatch.setattr("runpy.run_module", lambda name, **_kw: ran.append((name, sys.argv[1:])))
    monkeypatch.setattr("runpy.run_path", lambda path, **_kw: ran.append((path, sys.argv[1:])))

    def dispatch(*args: str):
        monkeypatch.setattr(sys, "argv", ["hermes", *args])
        ran.clear()
        try:
            _frozen_entry.dispatch()
        except SystemExit as exc:
            return exc.code, list(ran)
        return sys.argv[1:], list(ran)

    return dispatch


@pytest.mark.parametrize("args", [
    ("-I", "-c", "import os, sys, runpy; runpy.run_module('hermes_cli.default_plugins')"),
    ("-I", "-B", "-X", "pycache_prefix=/x", "-c", "print(1)", "arg"),
    ("-c", "import hermes_cli.web_server"),
    ("-c", "import os"),
    ("-m", "browser_harness.admin"),
    ("-m", "tools.browser_use_shot"),
    ("unlisted.py",),
    ("-c", "import base64; print(base64.b64encode(b'x'))"),
    ("-c", "from tools.skills_sync import sync_skills\nsync_skills()"),
    ("-m", "hermes_cli.default_plugins"),
    ("-P", "-m", "pip", "install", "x"),
    ("-I", "-m", "plugins.web.ddgs.provider"),
    ("-m", "pip", "install", "x"),
    ("-m", "playwright", "install-deps", "chromium"),
    ("-I", "/somewhere/script.py"),
    ("-I", "-S", "-B", "/somewhere/cron/script_reader.py", "/somewhere/job.sh", "1048576"),
    ("-I", "-S", "-B", "-m", "cron.jobs"),
    ("/somewhere/gateway_bootstrap.py", "--start"),
    ("-I",),
])
def test_interpreter_command_lines_are_refused(run, args):
    assert run(*args) == (2, [])


@pytest.mark.parametrize("args", [
    (), ("chat", "-q", "hi"), ("-m", "openai/gpt-5.5", "chat"), ("-m", "claude-opus-5.5"), ("-c",), ("-c", "my session"),
    ("-c", "import notes"), ("-c", "from yesterday"), ("-p", "work", "gateway", "run"), ("__run-script", "x.py"),
])
def test_cli_command_lines_are_left_alone(run, args):
    assert run(*args) == (list(args), [])


def test_listed_modules_run_and_the_cli_module_is_the_cli(run):
    assert run("-m", "cron.scheduler", "--ack-file", "a") == (0, [("cron.scheduler", ["--ack-file", "a"])])
    assert run("-I", "-S", "-B", "-m", "cron.script_reader", "job.sh", "1048576") == (
        0,
        [("cron.script_reader", ["job.sh", "1048576"])],
    )
    worker = "plugins.web.ddgs._search_worker"
    assert run("-m", worker) == (0, [(worker, [])])
    assert run("-P", "-m", "hermes_cli.plugin_host_child") == (0, [("hermes_cli.plugin_host_child", [])])
    assert run("-P", "-m", "hermes_cli.main", "update", "--check") == (["update", "--check"], [])


@pytest.mark.parametrize("module", ["browser_harness.run", "browser_harness.daemon", "tools.browser_use_worker"])
def test_browser_workers_dispatch_without_booting_the_cli(run, monkeypatch, module):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.delenv("BH_TELEMETRY", raising=False)
    monkeypatch.delenv("BH_UPDATE_CHECK", raising=False)
    assert run("-m", module, "arg") == (0, [(module, ["arg"])])
    assert os.environ["BH_TELEMETRY"] == "0"
    assert os.environ["BH_UPDATE_CHECK"] == "0"
    monkeypatch.setenv("BH_TELEMETRY", "1")
    assert run("-m", module) == (0, [(module, [])])
    assert os.environ["BH_TELEMETRY"] == "1"


def test_frozen_main_dispatches_cron_script_reader_and_refuses_raw_script(tmp_path):
    """[CN-fork] P-210: frozen entry runs `-m cron.script_reader` with exact framed output and refuses raw .py paths."""
    from cron import script_reader

    target = tmp_path / "sample.sh"
    body = b"#!/bin/sh\necho frozen-reader-ok\n"
    target.write_bytes(body)
    probe = (
        "import runpy, sys\n"
        "sys.frozen = True\n"
        "sys.argv = ['hermes', *sys.argv[1:]]\n"
        "runpy.run_module('hermes_cli._frozen_main', run_name='__main__')\n"
    )
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(ROOT)}
    allowed = subprocess.run(
        [sys.executable, "-c", probe, "-I", "-S", "-B", "-m", "cron.script_reader", str(target), "1048576"],
        cwd=ROOT, capture_output=True, timeout=60, env=env, check=False,
    )
    assert allowed.returncode == 0, allowed.stderr
    assert allowed.stdout == script_reader.TEXT + body + script_reader.END

    refused = subprocess.run(
        [sys.executable, "-c", probe, "-I", "-S", "-B", str(ROOT / "cron" / "script_reader.py"), str(target), "1048576"],
        cwd=ROOT, capture_output=True, timeout=60, env=env, check=False,
    )
    assert refused.returncode == 2
    assert refused.stdout == b""
    assert b"no Python interpreter" in refused.stderr


def test_tui_helpers_run_only_from_the_runtime(run, monkeypatch, tmp_path):
    helper = tmp_path / "tui" / "dist" / "scripts" / "gateway_bootstrap.py"
    helper.parent.mkdir(parents=True)
    helper.touch()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "hermes"))
    assert run(str(helper), "--start") == (0, [(str(helper), ["--start"])])
    (helper.parent / "other.py").touch()
    assert run(str(helper.parent / "other.py")) == (2, [])


def test_refusal_happens_before_any_boot_step(tmp_path):
    probe = (
        "import runpy, sys\n"
        "sys.frozen = True\n"
        "sys.argv = ['hermes', '-I', '-c', 'import hermes_bootstrap; print(1)']\n"
        "try:\n"
        "    runpy.run_module('hermes_cli._frozen_main', run_name='__main__')\n"
        "finally:\n"
        "    print('booted' if 'hermes_bootstrap' in sys.modules else 'not booted')\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, encoding="utf-8", timeout=60,
                          env={**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(ROOT)}, check=False)
    assert (done.returncode, done.stdout.strip()) == (2, "not booted"), done.stderr
    assert "no Python interpreter" in done.stderr


def test_the_release_build_freezes_the_guarded_entry():
    workflow = (ROOT / ".github/workflows/release-runtime.yml").read_text(encoding="utf-8")
    assert "\n            hermes_cli/_frozen_main.py\n" in workflow
    assert "\n            hermes_cli/main.py\n" not in workflow


def test_frozen_default_plugins_never_start_an_installer(monkeypatch, tmp_path):
    from hermes_cli import default_plugins

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(default_plugins, "_popen_detached", lambda argv: pytest.fail(f"started {argv}"))
    assert default_plugins.step_install_default_plugins() == {"ok": True, "skipped": "frozen-runtime"}
    assert default_plugins.spawn_install() is False
    code, _payload = default_plugins.ensure_defaults(homes=[tmp_path], timeout=1)
    assert code == default_plugins.ENSURE_EXIT_SKIPPED


def test_frozen_helpers_are_started_in_a_form_the_entry_accepts(run, monkeypatch, tmp_path):
    from bots.dm_delivery import runner_head
    from hermes_cli._launchers import runtime_command

    # A second copy of the module: the suite's conftest replaces ``spawn_prune`` in the imported one.
    spec = importlib.util.spec_from_file_location("hermes_constants_scratch_detach", ROOT / "hermes_constants_scratch_detach.py")
    detach = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(detach)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    started = []
    # v1.0 hands the pass to init through an intermediate it waits on briefly.
    monkeypatch.setattr("hermes_cli._subprocess_compat.popen_detached",
                        lambda argv, **_kw: started.append(argv) or types.SimpleNamespace(wait=lambda timeout=None: 0))
    detach.spawn_prune(tmp_path)
    if started[0][2:4] == ["-c", detach._TRAMPOLINE]:
        # The hand-to-init intermediate: the entry runs exactly this snippet (its parent half here, which exits
        # at once), and the child it execs is the worker module form below.
        def _parent_exit(code):
            raise SystemExit(code)

        monkeypatch.setattr(os, "fork", lambda: 1)
        monkeypatch.setattr(os, "_exit", _parent_exit)
        assert run(*started[0][1:])[0] == 0
        assert run(*started[0][5:])[0] == 0
        assert run("-I", "-c", detach._TRAMPOLINE.replace("execv", "execvp"), "x")[0] == 2  # nothing else runs
    else:
        assert run(*started[0][1:])[0] == 0
    assert run(*runner_head()[1:], "--wait-reply", "x")[0] == 0
    assert run(*runtime_command(ROOT, ["a"], module="gateway.cgroup_cleanup")[1:])[0] == 0
    assert run(*runtime_command(ROOT, module="hermes_cli.default_plugins")[1:])[0] == 2
    from cron import lifecycle_guard

    reader_argv = lifecycle_guard._reader_argv(tmp_path / "job.sh", 1024)
    assert run(*reader_argv[1:]) == (0, [("cron.script_reader", [str(tmp_path / "job.sh"), "1024"])])


def test_frozen_file_tools_run_their_snippets_in_a_child(monkeypatch, tmp_path):
    from terminal_backends.local import LocalEnvironment
    from tools.builtin.files.operations import ShellFileOperations

    target = tmp_path / "删我.txt"
    target.write_text("x", encoding="utf-8")
    operations = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    assert operations.delete_file(str(target)).error is None
    assert not target.exists()


# The frozen runtime has no pip, source builds or in-place updates.
_REFUSED = {"compileall", "hermes_cli.update_restart_recovery", "pip", "piper.download_voices", "playwright"}


def test_every_module_started_on_sys_executable_is_accounted_for():
    """A new upstream helper process must be added to WORKER_MODULES or to _REFUSED."""
    found = set()
    for package in sorted(_frozen_entry._FIRST_PARTY):
        for path in (ROOT / package).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "sys.executable" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, (ast.List, ast.Tuple)) or "sys.executable" not in ast.unparse(node):
                    continue
                items = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
                found.update(items[i + 1] for i, item in enumerate(items[:-1]) if item == "-m" and items[i + 1])
    assert found - {"hermes_cli.main"} <= _frozen_entry.WORKER_MODULES | _REFUSED
    assert {"agent.managed_worker", "cron.scheduler"} <= found
