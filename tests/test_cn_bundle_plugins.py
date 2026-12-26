"""[CN-fork] P-117: mirrored plugins and ripgrep ship inside the frozen runtime, so PM is never asked."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path

import pytest
import hermes_yaml as yaml

ROOT = Path(__file__).resolve().parents[1]


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bundled(tmp_path_factory):
    plugins = tmp_path_factory.mktemp("bundle") / "plugins"
    _script("cn_bundle_plugins").bundle(plugins)
    return plugins


def test_every_mirrored_plugin_is_bundled(bundled):
    listed = yaml.safe_load((ROOT / "cn_plugin_mirror" / "MIRROR.yaml").read_text(encoding="utf-8"))["plugins"]
    placed = {p.name for category in ("platforms", "memory", "model-providers") for p in (bundled / category).iterdir()}
    assert placed == set(listed)
    for plugin in bundled.glob("*/*"):
        assert (plugin / "__init__.py").is_file() and (plugin / "plugin.yaml").is_file()
        assert not (plugin / "pyproject.toml").exists()


def test_platform_guards_are_off_only_in_the_copy(bundled):
    for plugin in (bundled / "platforms").iterdir():
        call = f"    if core_ships_{plugin.name}():"
        assert not any(call in m.read_text(encoding="utf-8") for m in plugin.glob("*.py"))
        sources = (ROOT / "cn_plugin_mirror").glob(f"*/*/*/{plugin.name}/*.py")
        assert any(call in m.read_text(encoding="utf-8") for m in sources)


def test_bundling_refuses_to_replace_a_plugin(bundled):
    with pytest.raises(SystemExit, match="already exists"):
        _script("cn_bundle_plugins").bundle(bundled)


@pytest.mark.parametrize("ships", [True, False])
def test_left_core_migration_leaves_a_bundled_platform_alone(tmp_path, monkeypatch, ships):
    from hermes_cli.left_core_migration import LEFT_CORE
    from hermes_cli.left_core_migration import migrate

    bundled, home = tmp_path / "bundled", tmp_path / "home"
    home.mkdir()
    if ships:
        (bundled / "platforms" / "feishu").mkdir(parents=True)
        (bundled / "platforms" / "feishu" / "__init__.py").touch()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    (home / "config.yaml").write_text("_config_version: 1\n", encoding="utf-8")
    (home / ".env").write_text("FEISHU_APP_ID=x\nFEISHU_APP_SECRET=x\n", encoding="utf-8")
    rows = tuple(row for row in LEFT_CORE if row.plugin == "feishu")
    said: list[str] = []

    pending = migrate._pending(home, say=said.append, rows=rows)

    assert [row.plugin for row in pending] == ([] if ships else ["feishu"])
    assert said == []
    # Never recorded as installed: a later runtime without the bundled copy still has to install it.
    assert migrate._INSTALLED_KEY not in migrate._read_config(home)


def _archive(kind: str, binary: str) -> bytes:
    files, buffer = {f"rg-1/{binary}": b"binary", "rg-1/UNLICENSE": b"license", "rg-1/doc/rg.1": b"man"}, io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
    else:
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.mark.parametrize("kind,target,binary", [("zip", "win32-x64", "rg.exe"), ("tar", "darwin-arm64", "rg")])
def test_ripgrep_is_staged_with_its_license(tmp_path, kind, target, binary):
    data = _archive(kind, binary)
    staged = _script("cn_stage_ripgrep").stage(data, hashlib.sha256(data).hexdigest(), tmp_path / "ripgrep", target)
    assert staged.read_bytes() == b"binary"
    assert {p.name for p in staged.parent.iterdir()} == {binary, "UNLICENSE"}


def test_ripgrep_with_a_wrong_checksum_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="sha256"):
        _script("cn_stage_ripgrep").stage(_archive("tar", "rg"), "0" * 64, tmp_path / "ripgrep", "linux-x64")
    assert not (tmp_path / "ripgrep").exists()


def test_frozen_search_uses_the_shipped_ripgrep(tmp_path, monkeypatch):
    import os
    import sys

    from tools.builtin.files import search

    binary = tmp_path / "ripgrep" / ("rg.exe" if os.name == "nt" else "rg")
    binary.parent.mkdir()
    binary.touch()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert search._bundled_rg() == str(binary).replace("\\", "/")


def test_release_workflow_freezes_every_openviking_module(bundled):
    # collect_submodules imports the plugin without hermes_bootstrap's module aliases and gives up on it, so its
    # modules are named one by one.
    workflow = (ROOT / ".github/workflows/release-runtime.yml").read_text(encoding="utf-8")
    for module in (bundled / "memory" / "openviking").glob("*.py"):
        name = "plugins.memory.openviking" + ("" if module.stem == "__init__" else f".{module.stem}")
        assert f"--hidden-import {name} " in workflow


def test_release_workflow_bundles_before_freezing_and_smokes_the_result():
    workflow = (ROOT / ".github/workflows/release-runtime.yml").read_text(encoding="utf-8")
    order = [workflow.index(step) for step in (
        "python scripts/cn_bundle_plugins.py", "- name: Build self-contained executable",
        "python scripts/cn_stage_ripgrep.py", "- name: Sign macOS runtime payload",
        "scripts/smoke_runtime_bundled_plugins.py")]
    assert order == sorted(order)


def test_wecom_and_qqbot_patches_apply_cleanly_and_export_probe_keys(bundled, tmp_path):
    """[CN-fork] P-184 / P-185: mirror patches stay in sync with the tree and bundled env schemas carry probe keys."""
    import shutil
    import subprocess

    from gateway.platform_registry import PlatformEntry
    from hermes_cli.config import _manifest_env_info
    from hermes_cli.web_routers.messaging import _messaging_platform_payload
    from hermes_cli.web_server_messaging import _build_catalog_entry
    from tests.cn_plugin_mirror.conftest import load_mirror_plugin

    vendor = _script("cn_vendor_plugins")
    entries = {e["name"]: e for e in vendor._entries()}
    for name in ("wecom", "qqbot"):
        patches = sorted((ROOT / "cn_plugin_mirror" / "patches" / name).glob("*.patch"))
        assert patches, f"missing patches for {name}"
        scratch = tmp_path / f"patch-check-{name}"
        shutil.copytree(vendor._tree(entries[name]), scratch, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for patch in reversed(patches):
            subprocess.run(["git", "apply", "--reverse", str(patch)], cwd=scratch, check=True)
        for patch in patches:
            subprocess.run(["git", "apply", str(patch)], cwd=scratch, check=True)

    for name in ("wecom", "qqbot"):
        manifest = yaml.safe_load((bundled / "platforms" / name / "plugin.yaml").read_text(encoding="utf-8"))
        env_table = _manifest_env_info([(name, manifest)])
        entry = PlatformEntry(source="plugin", **load_mirror_plugin(name, "register").platform_kwargs())
        card = _build_catalog_entry(name, entry, env_table)
        by_key = {item["key"]: item for item in _messaging_platform_payload(card, {}, None)["env_vars"]}
        if name == "wecom":
            assert by_key["WECOM_BOT_ID"]["required"] is True
            assert by_key["WECOM_SECRET"]["required"] is True
            assert {"WECOM_DM_POLICY", "WECOM_GROUP_POLICY", "WECOM_ALLOWED_USERS"} <= set(by_key)
        else:
            assert {"QQ_DM_POLICY", "QQ_GROUP_POLICY", "QQ_MARKDOWN_SUPPORT"} <= set(by_key)
