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

from tools.file_operations_search import _bundled_rg

rg = _bundled_rg()
if getattr(sys, "frozen", False):
    assert rg and Path(rg).is_relative_to(Path(sys._MEIPASS).as_posix()), rg
    print(subprocess.run([rg, "--version"], check=True, capture_output=True, encoding="utf-8").stdout.splitlines()[0])

assert pm_requests == [], pm_requests
print("Bundled CN plugins OK, PM requests: 0")
