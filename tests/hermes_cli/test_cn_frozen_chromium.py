"""[CN-fork] P-127: a frozen runtime installs Chromium itself, in process, and refuses every other PM package."""
from __future__ import annotations

import sys

import pytest

import pm.client
import pm.install
from browser import launcher
from hermes_cli import cn_bundled_only
from hermes_cli.browser_runtime import chromium_missing_hint


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(home / "tools"))
    # What the Desktop sets on its dashboard (src/process/dashboard.rs).
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    monkeypatch.delenv("TERMUX_VERSION", raising=False)
    monkeypatch.setattr(launcher, "_autoinstall_attempted", False)
    monkeypatch.setattr(launcher, "running_in_docker", lambda: False)
    return home


@pytest.fixture
def frozen(home, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return home


@pytest.fixture
def direct(monkeypatch):
    """The install code the worker runs, recorded instead of downloading; reaching the worker fails the test."""
    monkeypatch.setattr(pm.client, "_request", lambda *a, **kw: pytest.fail(f"reached the PM worker: {a}"))
    calls = []

    def ensure(name, **kwargs):
        calls.append((name, kwargs.get("explicit")))

    monkeypatch.setattr(pm.install, "ensure", ensure)
    return calls


def _config(home, text):
    (home / "config.yaml").write_text(text, encoding="utf-8")


def test_source_install_is_not_affected(home, direct):
    assert not cn_bundled_only.installs_in_process("chromium")
    assert not cn_bundled_only.frozen_lazy_install_allowed("chromium")
    assert not launcher._maybe_autoinstall_chromium()  # HERMES_DISABLE_LAZY_INSTALLS still wins here
    assert chromium_missing_hint() == "Chromium is not installed: run `hermes pm install chromium`."
    assert direct == []


def test_frozen_chromium_is_fetched_in_process(frozen, direct):
    pm.client.ensure("chromium", explicit=True)
    assert direct == [("chromium", True)]


def test_frozen_refuses_other_packages_in_chinese(frozen, monkeypatch):
    """P-122 still answers for everything outside the whitelist, before any worker or download."""
    monkeypatch.setattr(pm.install, "ensure", lambda *a, **kw: pytest.fail("installed in process"))
    monkeypatch.setattr(pm.client, "_worker_command", lambda *a, **kw: pytest.fail("started a worker"))
    with pytest.raises(pm.install.InstallError, match=cn_bundled_only.PACKAGES_REFUSED):
        pm.client.ensure("node", explicit=True)


def test_desktop_lazy_bridge_does_not_hold_back_chromium(frozen, direct):
    assert cn_bundled_only.frozen_lazy_install_allowed("chromium")
    assert not cn_bundled_only.frozen_lazy_install_allowed("node")
    assert pm.install._frozen_lazy_allowed("chromium")
    assert launcher._maybe_autoinstall_chromium()
    assert direct == [("chromium", False)]


@pytest.mark.parametrize("config", ["security:\n  allow_lazy_installs: false\n", "security: [unclosed\n"])
def test_user_setting_and_broken_config_still_refuse(frozen, direct, config):
    _config(frozen, config)
    assert not cn_bundled_only.frozen_lazy_install_allowed("chromium")
    assert not launcher._maybe_autoinstall_chromium()
    assert direct == []
    assert "已在设置中关闭" in chromium_missing_hint()


def test_frozen_hint_after_a_failed_download(frozen):
    hint = chromium_missing_hint()
    assert "自动下载没有成功" in hint and "hermes pm install chromium" in hint


@pytest.fixture
def cli(frozen, monkeypatch):
    import pm.cli
    import pm.runtime

    monkeypatch.setattr(pm.runtime, "run_cli", lambda *a: pytest.fail("frozen CLI re-ran itself in PM's runtime"))
    installed = []
    monkeypatch.setattr(pm.cli, "_install_names", lambda names, *a, **kw: installed.append(names) or 0)
    return pm.cli.main, installed


@pytest.mark.parametrize("argv", [["install", "chromium"], ["install", "agent-browser"],
                                  ["install", "chromium", "chromium"]])
def test_frozen_cli_installs_chromium_in_process(cli, argv):
    main, installed = cli
    assert main(argv) == 0
    assert installed == [["chromium"]]


@pytest.mark.parametrize("argv", [["install"], ["install", "ffmpeg"], ["install", "chromium", "node"],
                                  ["install", "chromium", "--extra", "matrix"],
                                  ["install", "chromium", "--target", "linux-x64"], ["doctor"]])
def test_frozen_cli_refuses_everything_else(cli, capsys, argv):
    main, installed = cli
    assert main(argv) == 1
    assert installed == []
    assert cn_bundled_only.PACKAGES_REFUSED in capsys.readouterr().err


def test_listing_tools_never_provisions_chromium(frozen, direct, monkeypatch):
    """Only a real browser call may download: the tool list's availability check must not (Desktop first-run)."""
    from tools.browser_use_cli import browser_exec_available
    monkeypatch.setattr(launcher, "chromium_ready", lambda: pytest.fail("availability check reached Chromium"))
    monkeypatch.setattr(launcher, "_maybe_autoinstall_chromium", lambda: pytest.fail("availability check installs"))
    browser_exec_available()
    assert direct == []
