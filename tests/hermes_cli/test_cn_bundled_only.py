"""[CN-fork] P-122: a frozen runtime refuses every plugin install before anything is fetched or written."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import threading

import pytest

from hermes_cli import cn_bundled_only
from hermes_cli.cn_bundled_only import INSTALL_REFUSED, UPDATE_REFUSED, install_refusal, update_refusal


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    bundled = tmp_path / "bundled"
    for name in ("platforms/feishu", "memory/mem0"):
        (bundled / name).mkdir(parents=True)
        (bundled / name / "plugin.yaml").write_text(f"name: {name}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    return home


@pytest.fixture
def frozen(home, monkeypatch):
    """The frozen runtime, where any process or catalog read before the refusal fails the test."""
    def reached(*args, **_kwargs):
        raise AssertionError(f"reached past the refusal: {args}")

    from hermes_cli import plugin_catalog, plugins_cmd
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(subprocess, "Popen", reached)
    monkeypatch.setattr(plugins_cmd, "_clone_plugin_repo", reached)
    for name in ("load_catalog_live", "get_live_catalog_entry"):
        monkeypatch.setattr(plugin_catalog, name, reached)
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    yield home
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


def test_source_install_is_not_affected(home):
    assert install_refusal("obsidian") is None
    assert install_refusal("feishu") is None
    assert update_refusal() is None


@pytest.mark.parametrize("identifier", ["obsidian", "owner/repo", "https://github.com/owner/repo.git", "../feishu", ""])
def test_frozen_refuses_other_plugins(frozen, identifier):
    assert install_refusal(identifier) == INSTALL_REFUSED


@pytest.mark.parametrize("name", ["feishu", "mem0"])
def test_frozen_says_a_bundled_plugin_is_already_there(frozen, name):
    assert install_refusal(name) == f"插件 {name} 已随当前版本预装，不需要安装。"


def _cli(call, capsys):
    with pytest.raises(SystemExit) as exit_info:
        call()
    assert exit_info.value.code == 1
    return "".join(capsys.readouterr().out.split())


def test_cli_install_update_and_pack(frozen, capsys):
    from hermes_cli.plugin_packs import cmd_pack_install
    from hermes_cli.plugins_cmd import cmd_install
    from hermes_cli.plugins_cmd_update import cmd_update
    from hermes_cli.plugins_cmd_update_all import cmd_update_all
    assert INSTALL_REFUSED in _cli(lambda: cmd_install("obsidian"), capsys)
    assert INSTALL_REFUSED in _cli(lambda: cmd_pack_install("https://example.com/pack.yaml"), capsys)
    assert UPDATE_REFUSED.replace(" ", "") in _cli(lambda: cmd_update("obsidian"), capsys)
    assert UPDATE_REFUSED.replace(" ", "") in _cli(cmd_update_all, capsys)


def test_dashboard_desktop_and_inspect(frozen):
    from hermes_cli.desktop_plugin_install import install_desktop_plugin
    from hermes_cli.plugins_cmd import dashboard_install_plugin
    from hermes_cli.plugins_cmd_inspect import inspect_plugin_source
    from hermes_cli.plugins_cmd_update import dashboard_update_user_plugin
    for result in (
        dashboard_install_plugin("", force=False, enable=True, catalog_name="obsidian"),
        dashboard_install_plugin("owner/repo", force=True, enable=True),
        install_desktop_plugin("owner/repo", ref="a" * 40),
        inspect_plugin_source("", catalog_name="obsidian"),
    ):
        assert (result["ok"], result["error"]) == (False, INSTALL_REFUSED)
    assert dashboard_update_user_plugin("obsidian") == {"ok": False, "error": UPDATE_REFUSED}


def test_channels_page_install(frozen, monkeypatch):
    from hermes_cli import catalog_platform_listing
    monkeypatch.setattr(catalog_platform_listing, "_already_installed", lambda _name: None)
    assert catalog_platform_listing.install_catalog_platform("matrix") == {
        "ok": False, "error": INSTALL_REFUSED, "install_command": ""}


def test_channels_page_lists_its_platforms_without_the_catalog(frozen, monkeypatch):
    """P-125: the first list after an upgrade waited more than 30 s for a 6 MB catalog of plugins it cannot install."""
    from hermes_cli import catalog_platform_listing, plugin_catalog
    from hermes_cli.web_routers import messaging
    fetches = []
    monkeypatch.setattr(plugin_catalog, "fetch_live_catalog", lambda **_kwargs: fetches.append("fetch"))
    monkeypatch.setattr(catalog_platform_listing, "refresh_platform_plugins", lambda: None)
    rows = [{"id": name} for name in ("feishu", "weixin", "qqbot", "dingtalk", "wecom", "yuanbao")]
    monkeypatch.setattr(messaging, "_messaging_platform_catalog", lambda: rows)
    monkeypatch.setattr(messaging, "_platform_payloads", lambda _home, entries: entries)
    listing = asyncio.run(messaging.get_messaging_platforms())
    assert listing["platforms"] == rows
    assert listing["available"] == []
    assert fetches == []


def test_source_install_still_reads_the_catalog(home, monkeypatch):
    from hermes_cli import plugin_catalog
    from hermes_cli.catalog_platform_listing import available_catalog_platforms
    reads = []
    monkeypatch.setattr(plugin_catalog, "load_catalog_live", lambda: reads.append("read") or [])
    assert available_catalog_platforms(provided=()) == []
    assert reads == ["read"]


def test_the_installer_every_surface_ends_in_refuses_too(frozen):
    from hermes_cli.plugins_cmd import PluginOperationError, _install_plugin_core
    with pytest.raises(PluginOperationError, match=INSTALL_REFUSED):
        _install_plugin_core("owner/repo", force=False)


def test_package_manager_request_is_refused_in_chinese(frozen):
    import pm.client
    from pm.package import InstallError
    with pytest.raises(InstallError, match=cn_bundled_only.PACKAGES_REFUSED):
        pm.client._request("ensure", {"name": "node"})


def test_bundled_plugin_is_enabled_and_disabled_without_the_worker(frozen):
    """PM's worker wrote the selection, so no toggle worked in a frozen runtime."""
    import hermes_yaml as yaml
    from hermes_cli.plugins_cmd import _set_plugin_enabled
    config = frozen / "config.yaml"
    original = config.read_bytes()
    config.write_text("# mine\nmodel: x\n", encoding="utf-8")
    _set_plugin_enabled("platforms/feishu", enable=True)
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["plugins"]["enabled"] == ["platforms/feishu"]
    _set_plugin_enabled("platforms/feishu", enable=False)
    saved = config.read_text(encoding="utf-8")
    assert yaml.safe_load(saved) == {"model": "x", "plugins": {"enabled": [], "disabled": ["platforms/feishu"]}}
    assert saved.startswith("# mine\n")
    config.write_bytes(original)


def test_enabling_a_plugin_that_needs_packages_is_refused(frozen):
    import shutil
    from hermes_cli.plugins_admission import AdmissionRefused
    from hermes_cli.plugins_cmd import _set_plugin_enabled
    plugin = frozen / "plugins" / "needy"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: needy\nversion: '1'\n", encoding="utf-8")
    (plugin / "__init__.py").write_text("def register(ctx): pass\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        "[project]\nname = 'needy'\nversion = '1'\ndependencies = ['left-pad']\n", encoding="utf-8")
    with pytest.raises(AdmissionRefused, match=cn_bundled_only.PACKAGES_REFUSED):
        _set_plugin_enabled("needy", enable=True)
    shutil.rmtree(plugin.parent)


def test_platforms_and_catalog_load_outside_the_process_wide_lock(home, monkeypatch):
    """P-121: loading adapters takes long on a first launch and the catalog may be downloaded; settings requests
    must not queue behind either."""
    from gateway.platform_registry import platform_registry
    from hermes_cli import catalog_platform_listing
    from hermes_cli.web_routers import messaging
    from hermes_cli.web_server_profiles import _SKILLS_PROFILE_LOCK
    free = []

    def probe():
        def _try():
            if got := _SKILLS_PROFILE_LOCK.acquire(blocking=False):
                _SKILLS_PROFILE_LOCK.release()
            free.append(got)
        thread = threading.Thread(target=_try)
        thread.start()
        thread.join()

    real = platform_registry.plugin_entries
    monkeypatch.setattr(catalog_platform_listing, "refresh_platform_plugins", lambda: None)
    monkeypatch.setattr(platform_registry, "plugin_entries", lambda: (probe(), real())[1])
    monkeypatch.setattr(messaging, "available_catalog_platforms", lambda: (probe(), [])[1])
    assert asyncio.run(messaging.get_messaging_platforms())["available"] == []
    assert free[0] is True
    assert free[-1] is True
