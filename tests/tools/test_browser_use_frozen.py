"""Frozen browser_exec must use the bundled workers without interpreter flags (Desktop #1182)."""

import importlib.util
import io
import os
import sys
from types import ModuleType, SimpleNamespace

import pytest

from tools import browser_use_cli as cli, browser_use_shot as shot


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(cli, "_find_cli", cli._find_cli_unpatched)
    monkeypatch.delenv("BH_TELEMETRY", raising=False)


@pytest.mark.parametrize("origin", [None, "frozen", "/bundle/browser_harness/__init__.pyc"])
def test_frozen_harness_uses_importability_without_a_site_dir(monkeypatch, origin):
    find_spec = importlib.util.find_spec
    spec = SimpleNamespace(origin=origin)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: spec if name == "browser_harness" else find_spec(name))
    assert cli.browser_exec_available() is True
    assert cli._find_cli() == [sys.executable, "-m", "browser_harness.run"]
    assert cli._harness_site_dir() is None
    spec = None
    assert cli.browser_exec_available() is False


@pytest.mark.parametrize(("override", "expected"), [(None, "0"), ("1", "1")])
def test_frozen_harness_child_env(monkeypatch, override, expected):
    inherited = {"PYTHONHOME": "foreign", "PYTHONPATH": "wrong-abi"}
    if override:
        inherited["BH_TELEMETRY"] = override
    monkeypatch.setattr("browser.session.build_browser_env", inherited.copy)
    env = cli._base_subprocess_env()
    assert "PYTHONPATH" not in env and "PYTHONHOME" not in env
    assert env["BH_TELEMETRY"] == expected


def test_frozen_command_wraps_only_the_harness_and_retains_arguments():
    cmd = ["runtime", "-m", "browser_harness.run"]
    worker = ["runtime", "-m", "tools.browser_use_worker", "--activate", "if-cloud"]
    assert shot.harness_command(cmd, "if-cloud") == worker
    assert shot.harness_command([*cmd, "--version"], "if-cloud") == [*worker, "--version"]
    assert shot.harness_command(["custom"], "always") == ["custom"]


@pytest.mark.parametrize(("activate", "args"), [("never", []), ("always", ["--version"])])
def test_worker_installs_bundled_helpers_before_runpy(monkeypatch, tmp_path, activate, args):
    from tools import browser_use_worker

    monkeypatch.setattr(os, "environ", os.environ.copy())
    helpers = ModuleType("browser_harness.helpers")

    def original():
        pass

    original.__module__ = helpers.__name__
    helpers.capture_screenshot = helpers.new_tab = helpers.current_tab = helpers.cdp = original
    package = ModuleType("browser_harness")
    package.helpers = helpers
    monkeypatch.setitem(sys.modules, "browser_harness", package)
    monkeypatch.setitem(sys.modules, "browser_harness.helpers", helpers)
    monkeypatch.setattr(shot, "__file__", str(tmp_path / "browser_use_shot.pyc"))
    monkeypatch.setattr(sys, "argv", ["worker", "--activate", activate, *args])
    monkeypatch.setattr(sys, "stdin", io.StringIO("print('payload')"))
    called = []

    def invoke(name, *, run_name, alter_sys):
        called.append((name, run_name, alter_sys, sys.argv[1:], sys.stdin.read()))
        assert os.environ["BH_TELEMETRY"] == "0"
        assert helpers.capture_screenshot is not original
        assert (helpers.new_tab is original) == (activate == "never")
        assert callable(helpers.inspect_compact) and callable(helpers.by_role)

    monkeypatch.setattr("runpy.run_module", invoke)
    browser_use_worker.main()
    assert called == [("browser_harness.run", "__main__", True, args, "print('payload')")]
