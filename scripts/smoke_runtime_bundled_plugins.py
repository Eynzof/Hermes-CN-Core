"""[CN-fork] P-117: the pre-bundled CN plugins load in the frozen runtime without asking PM for anything.

Run through the frozen binary's ``__run-script`` with HERMES_HOME set to a scratch directory. Every request to
PM's worker fails the smoke: in a frozen runtime it could only fail on the user's machine.
"""
import os
import subprocess
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    import hermes_bootstrap

import pm.client

assert getattr(sys, "frozen", False) or os.environ.get("HERMES_SMOKE_ALLOW_SOURCE") == "1", (
    "Run this smoke test with the frozen runtime")
home = Path(os.environ["HERMES_HOME"])
home.mkdir(parents=True, exist_ok=True)

PLATFORMS = {
    "feishu": {"FEISHU_APP_ID": "x", "FEISHU_APP_SECRET": "x"},
    "weixin": {"WEIXIN_ACCOUNT_ID": "x", "WEIXIN_TOKEN": "x"},
    "qqbot": {"QQ_APP_ID": "x", "QQ_CLIENT_SECRET": "x"},
    "dingtalk": {"DINGTALK_CLIENT_ID": "x", "DINGTALK_CLIENT_SECRET": "x"},
    "wecom": {"WECOM_BOT_ID": "x", "WECOM_SECRET": "x"},
    "yuanbao": {"YUANBAO_APP_ID": "x", "YUANBAO_APP_SECRET": "x"},
}
PROVIDERS = ("openviking", "hindsight", "mem0", "supermemory", "honcho", "retaindb", "byterover")

pm_requests = []


def refuse(operation, *_args, **_kwargs):
    pm_requests.append(operation)
    raise RuntimeError(f"PM request {operation!r} in the bundled plugin smoke")


pm.client._request = refuse

# A home from before the split that uses every platform: the left-core migration must leave it alone.
(home / "config.yaml").write_text("_config_version: 1\nmodel:\n  default: test\n", encoding="utf-8")
for env in PLATFORMS.values():
    os.environ.update(env)

from hermes_cli.left_core_migration import LEFT_CORE
from hermes_cli.left_core_migration.migrate import _pending

said = []
rows = tuple(row for row in LEFT_CORE if row.plugin in PLATFORMS)
assert {row.plugin for row in rows} == set(PLATFORMS), rows
assert _pending(home, say=said.append, process_env=True, rows=rows) == [], "left-core migration wants an install"
assert said == [], said

from hermes_cli.plugins import discover_plugins

discover_plugins(force=True)

from gateway.platform_registry import platform_registry

for name in (*PLATFORMS, "wecom_callback"):
    entry = platform_registry.get(name)
    assert entry is not None, f"platform {name} did not register"
    assert entry.check_fn(), f"platform {name}: requirements are not met"
    print(f"platform {name}: OK")

# [CN-fork] P-210: built-in Telegram platform must also report its SDK ready with zero PM requests.
tg_entry = platform_registry.get("telegram")
assert tg_entry is not None, "platform telegram did not register"
assert tg_entry.check_fn() is True, "platform telegram: requirements are not met"
print("platform telegram: OK")

# [CN-fork] P-184 / P-185 / P-189: desktop capability probe keys must appear in the exported messaging env schema.
from hermes_cli.web_routers.messaging import _messaging_platform_payload
from hermes_cli.web_server_messaging import _messaging_platform_catalog

catalog_by_id = {row["id"]: row for row in _messaging_platform_catalog()}
dingtalk_env = {item["key"]: item for item in _messaging_platform_payload(catalog_by_id["dingtalk"], {}, None)["env_vars"]}
assert dingtalk_env["DINGTALK_CLIENT_ID"]["required"] is True, dingtalk_env["DINGTALK_CLIENT_ID"]
assert dingtalk_env["DINGTALK_CLIENT_SECRET"]["required"] is True, dingtalk_env["DINGTALK_CLIENT_SECRET"]
assert {"DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"} <= set(dingtalk_env), sorted(dingtalk_env)
wecom_env = {item["key"]: item for item in _messaging_platform_payload(catalog_by_id["wecom"], {}, None)["env_vars"]}
assert wecom_env["WECOM_BOT_ID"]["required"] is True, wecom_env["WECOM_BOT_ID"]
assert wecom_env["WECOM_SECRET"]["required"] is True, wecom_env["WECOM_SECRET"]
assert {"WECOM_DM_POLICY", "WECOM_GROUP_POLICY", "WECOM_ALLOWED_USERS"} <= set(wecom_env), sorted(wecom_env)
qqbot_env = {item["key"]: item for item in _messaging_platform_payload(catalog_by_id["qqbot"], {}, None)["env_vars"]}
assert {"QQ_DM_POLICY", "QQ_GROUP_POLICY", "QQ_MARKDOWN_SUPPORT"} <= set(qqbot_env), sorted(qqbot_env)
print("Platform env schema probes (dingtalk/wecom/qqbot): OK")

qr_library_loaded = "PIL" in sys.modules

from tools.registry import registry

tools = {entry.name for entry in registry.get_all_entries()}
assert "feishu_doc_read" in tools, sorted(t for t in tools if t.startswith("feishu"))

from hermes_cli.memory_provider_migration import provider_present
from plugins.memory import find_provider_dir, load_memory_provider

bundled = Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parents[1]) / "plugins" / "memory"
arm_windows = sys.platform == "win32" and os.environ.get("PROCESSOR_ARCHITECTURE", "").upper() == "ARM64"
for name in PROVIDERS:
    if name == "mem0" and arm_windows:
        continue  # grpcio has no win_arm64 wheel: that build ships without the SDK
    assert provider_present(name, home) and Path(find_provider_dir(name)).resolve() == (bundled / name).resolve(), name
    assert load_memory_provider(name) is not None, f"memory provider {name} did not load"
    print(f"memory provider {name}: OK")
# Hindsight stays hidden on this kernel (D-0061): its client is not frozen. The other SDKs are.
for module in ("supermemory", "honcho", *(() if arm_windows else ("mem0",))):
    __import__(module)

from tools.builtin.files.search import _bundled_rg

rg = _bundled_rg()
if getattr(sys, "frozen", False):
    assert rg and Path(rg).is_relative_to(Path(sys._MEIPASS).as_posix()), rg
    print(subprocess.run([rg, "--version"], check=True, capture_output=True, encoding="utf-8").stdout.splitlines()[0])

# [CN-fork] P-120: clearing the Desktop's conflict marker on a fresh home must not look like a running gateway.
import gateway.status as gateway_status

assert gateway_status.read_runtime_status() is None, gateway_status.read_runtime_status()
argv, sys.argv = sys.argv, ["hermes", "gateway", "restart"]
gateway_status.set_gateway_conflict(None)
assert gateway_status.get_running_pid() is None, "the gateway would refuse to start: it sees itself"
sys.argv = argv

# [CN-fork] P-121: the first launch is slow. Bundled plugins get a longer deadline, and Feishu leaves PIL alone.
from hermes_cli.plugins import get_plugin_manager
from hermes_cli.plugins_loader import _plugin_load_timeout

feishu = next(p for p in get_plugin_manager()._plugins.values() if p.manifest.name == "feishu")
assert feishu.manifest.source == "bundled" and _plugin_load_timeout(feishu) == 60, feishu.manifest
assert qr_library_loaded is False, "loading the platforms imported PIL"

# [CN-fork] P-122: another plugin is refused at once, in Chinese, with nothing fetched or left behind.
if getattr(sys, "frozen", False):
    from hermes_cli.cn_bundled_only import INSTALL_REFUSED
    from hermes_cli.plugins_cmd import cmd_install, dashboard_install_plugin

    before = sorted(home.rglob("*"))
    assert dashboard_install_plugin("", force=False, enable=True, catalog_name="obsidian") == {
        "ok": False, "error": INSTALL_REFUSED}
    assert "已随当前版本预装" in dashboard_install_plugin("", force=False, enable=True, catalog_name="feishu")["error"]
    try:
        cmd_install("owner/repo")
    except SystemExit as exc:
        assert exc.code == 1, exc.code
    else:
        raise AssertionError("the install was not refused")
    assert sorted(home.rglob("*")) == before, set(home.rglob("*")) - set(before)
    print("Install of another plugin: refused")
    from hermes_cli.plugins_cmd import _set_plugin_enabled
    from pm.plugins_state import read_home_selection

    for enable, where in ((False, "disabled"), (True, "enabled")):
        _set_plugin_enabled("platforms/feishu", enable=enable)
        assert "platforms/feishu" in read_home_selection(home)["plugins"][where], read_home_selection(home)
    print("Disable and enable a bundled plugin: OK")

    # [CN-fork] P-125: the Channels page lists the bundled platforms without downloading the plugin catalog.
    import asyncio

    import httpx
    from hermes_cli.web_routers.messaging import get_messaging_platforms

    downloads = []

    def no_network(*args, **_kwargs):
        downloads.append(args)
        raise RuntimeError("network request while listing platforms")

    httpx.stream = no_network
    listing = asyncio.run(get_messaging_platforms())
    assert set(PLATFORMS) <= {row["id"] for row in listing["platforms"]}, [row["id"] for row in listing["platforms"]]
    assert listing["available"] == [] and downloads == [], downloads
    assert not (home / "cache" / "plugin-catalog.json").exists()
    listed_by_id = {row["id"]: row for row in listing["platforms"]}
    listed_dingtalk = {item["key"]: item for item in listed_by_id["dingtalk"]["env_vars"]}
    assert listed_dingtalk["DINGTALK_CLIENT_ID"]["required"] is True, listed_dingtalk["DINGTALK_CLIENT_ID"]
    assert listed_dingtalk["DINGTALK_CLIENT_SECRET"]["required"] is True, listed_dingtalk["DINGTALK_CLIENT_SECRET"]
    assert {"DINGTALK_DM_POLICY", "DINGTALK_ALLOWED_USERS"} <= set(listed_dingtalk), sorted(listed_dingtalk)
    listed_wecom = {item["key"]: item for item in listed_by_id["wecom"]["env_vars"]}
    assert listed_wecom["WECOM_SECRET"]["required"] is True, listed_wecom["WECOM_SECRET"]
    listed_qqbot = {item["key"]: item for item in listed_by_id["qqbot"]["env_vars"]}
    assert "QQ_DM_POLICY" in listed_qqbot, sorted(listed_qqbot)
    print("Platform list without the plugin catalog: OK")

# v1.0: the native Gemini provider left core; the CN runtime bundles the Google plugin (plugins/model-providers/google).
# Offline: its profiles register, the picker lists it and the left-core migration wants no install. No Gemini API call.
import socket

_saved = (socket.create_connection, socket.getaddrinfo, socket.socket.connect)


def _offline(*_args, **_kwargs):
    raise OSError("network request while checking the bundled Google provider")


socket.create_connection = socket.getaddrinfo = _offline  # ty: ignore[invalid-assignment]  -- deliberate offline stub, restored below
socket.socket.connect = _offline
try:
    from providers import get_provider_profile, list_providers

    for provider in ("gemini", "google-ai-ultra"):
        assert get_provider_profile(provider) is not None, f"provider {provider} is not registered"
    assert {"gemini", "google-ai-ultra"} <= {p.name for p in list_providers()}, sorted(p.name for p in list_providers())
    from hermes_cli.models_catalog_static import CANONICAL_PROVIDERS

    assert any(getattr(p, "slug", p) == "gemini" for p in CANONICAL_PROVIDERS), "gemini missing from the picker"
    google_rows = tuple(row for row in LEFT_CORE if row.plugin == "google")
    assert google_rows and _pending(home, say=said.append, process_env=True, rows=google_rows) == [], said
finally:
    socket.create_connection, socket.getaddrinfo, socket.socket.connect = _saved
print("Bundled Google (Gemini) provider offline: OK")

assert pm_requests == [], pm_requests
print("Bundled CN plugins OK, PM requests: 0")
