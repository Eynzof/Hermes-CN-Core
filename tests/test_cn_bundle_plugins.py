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


def test_cn_im_patches_apply_cleanly_and_export_probe_keys(bundled, tmp_path):
    """[CN-fork] P-184 / P-185 / P-189 / P-214: mirror patches stay in sync and bundled env schemas carry probe keys."""
    import shutil
    import subprocess

    from gateway.platform_registry import PlatformEntry
    from hermes_cli.config import _manifest_env_info
    from hermes_cli.web_routers.messaging import _messaging_platform_payload
    from hermes_cli.web_server_messaging import _build_catalog_entry
    from tests.cn_plugin_mirror.conftest import load_mirror_plugin

    vendor = _script("cn_vendor_plugins")
    entries = {e["name"]: e for e in vendor._entries()}
    for name in ("dingtalk", "wecom", "qqbot", "weixin", "yuanbao"):
        patches = sorted((ROOT / "cn_plugin_mirror" / "patches" / name).glob("*.patch"))
        assert patches, f"missing patches for {name}"
        scratch = tmp_path / f"patch-check-{name}"
        shutil.copytree(vendor._tree(entries[name]), scratch, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        original = {file.relative_to(scratch): file.read_bytes() for file in (scratch / name).rglob("*") if file.is_file()}
        for patch in reversed(patches):
            subprocess.run(["git", "apply", "--reverse", str(patch)], cwd=scratch, check=True)
        for patch in patches:
            subprocess.run(["git", "apply", str(patch)], cwd=scratch, check=True)
        replayed = {file.relative_to(scratch): file.read_bytes() for file in (scratch / name).rglob("*") if file.is_file()}
        assert replayed == original, f"{name} patch replay changed the shipped bytes"

    for name in ("dingtalk", "wecom", "qqbot"):
        manifest = yaml.safe_load((bundled / "platforms" / name / "plugin.yaml").read_text(encoding="utf-8"))
        env_table = _manifest_env_info([(name, manifest)])
        entry = PlatformEntry(source="plugin", **load_mirror_plugin(name, "register").platform_kwargs())
        card = _build_catalog_entry(name, entry, env_table)
        by_key = {item["key"]: item for item in _messaging_platform_payload(card, {}, None)["env_vars"]}
        if name == "dingtalk":
            assert by_key["DINGTALK_CLIENT_ID"]["required"] is True
            assert by_key["DINGTALK_CLIENT_SECRET"]["required"] is True
            assert {"DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"} <= set(by_key)
        elif name == "wecom":
            assert by_key["WECOM_BOT_ID"]["required"] is True
            assert by_key["WECOM_SECRET"]["required"] is True
            assert {"WECOM_DM_POLICY", "WECOM_GROUP_POLICY", "WECOM_ALLOWED_USERS"} <= set(by_key)
        else:
            assert {"QQ_DM_POLICY", "QQ_GROUP_POLICY", "QQ_MARKDOWN_SUPPORT"} <= set(by_key)


def test_bundled_plugins_messaging_catalog_and_api_expose_dingtalk_probe_keys(bundled, tmp_path):
    """[CN-fork] P-189: end-to-end bundled plugin catalog + GET /api/messaging/platforms under HERMES_BUNDLED_PLUGINS."""
    import json
    import os
    import subprocess
    import sys

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("_config_version: 1\n", encoding="utf-8")
    probe = (
        "import asyncio, json\n"
        "from hermes_cli.web_routers.messaging import _catalog_lookup, get_messaging_platforms\n"
        "from hermes_cli.web_server_messaging import _card_env_table\n"
        "catalog = {pid: list((_catalog_lookup(pid) or {}).get('env_vars', ())) "
        "for pid in ('dingtalk', 'wecom', 'qqbot', 'feishu', 'weixin')}\n"
        "listing = asyncio.run(get_messaging_platforms())\n"
        "api = {p['id']: {f['key']: {'required': f['required'], 'is_password': f['is_password']} "
        "for f in p['env_vars']} for p in listing['platforms'] "
        "if p['id'] in ('dingtalk', 'wecom', 'qqbot', 'feishu', 'weixin')}\n"
        "env_table = _card_env_table()\n"
        "print(json.dumps({'catalog': catalog, 'api': api, "
        "'has_allow_all_in_table': 'DINGTALK_ALLOW_ALL_USERS' in env_table}))\n"
    )
    env = {**os.environ, "HERMES_HOME": str(home), "HERMES_BUNDLED_PLUGINS": str(bundled),
           "HERMES_DISABLE_LAZY_INSTALLS": "1"}
    proc = subprocess.run([sys.executable, "-c", probe], env=env, cwd=ROOT, check=True, capture_output=True, text=True)
    data = json.loads(proc.stdout.strip().splitlines()[-1])

    assert {"DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET", "DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"} <= set(
        data["catalog"]["dingtalk"])
    assert data["has_allow_all_in_table"] is True
    dt_api = data["api"]["dingtalk"]
    assert dt_api["DINGTALK_CLIENT_ID"] == {"required": True, "is_password": False}
    assert dt_api["DINGTALK_CLIENT_SECRET"] == {"required": True, "is_password": True}
    assert {"DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"} <= set(dt_api)
    assert data["api"]["wecom"]["WECOM_SECRET"] == {"required": True, "is_password": True}
    assert "WECOM_DM_POLICY" in data["api"]["wecom"]
    assert "QQ_DM_POLICY" in data["api"]["qqbot"]
    assert {"FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_ALLOWED_USERS"} <= set(data["api"]["feishu"])
    assert {"WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN", "WEIXIN_DM_POLICY"} <= set(data["api"]["weixin"])
