"""[CN-fork] P-118: fail the runtime build if first-party modules or the session store are missing from it.

PyInstaller drops a folder without ``__init__.py`` from ``--collect-submodules`` silently. v0.23 keeps most SQLite
repositories in such folders, so a runtime that passed every other check could not store a session.

Run from a source checkout: ``HERMES_HOME=<empty dir> <runtime> __run-script scripts/smoke_runtime_core.py``.
"""
import importlib.metadata
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    "acp_adapter", "agent", "approval", "bots", "browser", "cron", "gateway", "hermes_agent", "hermes_cli",
    "hermes_platform", "persistence", "pm", "providers", "session_rules", "speech", "terminal_backends", "tools",
    "tui_gateway", "utils",
)
# Root modules nothing in the runtime imports: developer tools and names kept for source installs.
NOT_SHIPPED = {
    "batch_runner", "conftest", "extract_config", "hermes_compress", "hermes_random", "hermes_sqlite",
    "hermes_state_registry", "setup", "toolset_distributions", "trajectory_compressor",
}


def source_modules():
    for path in sorted(ROOT.glob("*.py")):
        if path.stem not in NOT_SHIPPED:
            yield path.stem
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            parts = path.relative_to(ROOT).with_suffix("").parts
            yield ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def present(module):
    if module in sys.modules:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        return False


# [CN-fork] P-240: 0.1.13 ignores daemon --help and requires a healthy daemon even for
# print(). Serve only the CDP handshake on loopback and exercise the actual frozen IPC.
def _serve_cdp(ws):
    page = {"targetId": "smoke", "type": "page", "url": "about:blank"}
    replies = {"Target.getTargets": {"targetInfos": [page]}, "Target.attachToTarget": {"sessionId": "test"}}
    for frame in ws:
        request = json.loads(frame)
        ws.send(json.dumps({"id": request["id"], "result": replies.get(request["method"], {})}))


def _check_browser_workers(home, url):
    from hermes_cli._subprocess_compat import windows_hide_flags
    from tools.browser_use_cli import browser_exec_available
    from tools.browser_use_shot import harness_command

    assert browser_exec_available() is True
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BU_", "BH_", "BROWSER_HARNESS_"))}
    env.update(BH_HOME=home, BH_RUNTIME_DIR=home, BH_REQUIRE_EXISTING_DAEMON="1", BH_RECORD="0",
               BU_CDP_WS=url, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")

    def run(cmd, code="", expected=0):
        result = subprocess.run(cmd, env=env, cwd=home, input=code, capture_output=True, creationflags=windows_hide_flags(),
                                encoding="utf-8", errors="replace", timeout=45, check=False)
        assert result.returncode == expected, (cmd, result.returncode, result.stdout, result.stderr)
        if expected:
            assert "refused to run" in result.stderr, result
        return result.stdout.strip()

    cli = [sys.executable, "-m", "browser_harness.run"]
    worker = harness_command(cli, activate="never")
    version = importlib.metadata.version("browser-harness")
    assert run([*cli, "--version"]) == version
    assert run([*worker, "--version"]) == version
    run([sys.executable, "-c", "import os"], expected=2)
    run([sys.executable, "-m", "pip"], expected=2)

    endpoint = Path(home) / ("bu.port" if os.name == "nt" else "bu.sock")
    with subprocess.Popen([sys.executable, "-m", "browser_harness.daemon"], env=env,
                          cwd=home, stdin=subprocess.DEVNULL, creationflags=windows_hide_flags()) as daemon:
        try:
            deadline = time.monotonic() + 45
            while not endpoint.exists():
                if daemon.poll() is not None or time.monotonic() >= deadline:
                    log = Path(home) / "tmp" / "bu-default.log"
                    detail = log.read_text(encoding="utf-8-sig", errors="replace") if log.exists() else ""
                    raise RuntimeError(f"daemon did not start (exit {daemon.poll()}): {detail}")
                time.sleep(0.05)
            output = run(worker, """\
from browser_harness import helpers, telemetry
from fetch_use import fetch_sync
from PIL import Image
assert not telemetry.is_enabled()
assert helpers.capture_screenshot.__module__ == 'tools.browser_use_shot'
assert callable(capture_screenshot) and callable(inspect_compact) and callable(by_role)
print(cdp('Target.getTargets')['targetInfos'][0]['targetId'])
# The smoke process owns and reaps this daemon. --reload would wait on its unreaped PID.
assert helpers._send({'meta': 'shutdown'})['ok']
""")
            assert output == "smoke", output
            assert daemon.wait(timeout=15) == 0 and not endpoint.exists()
        finally:
            if daemon.poll() is None:
                daemon.kill()
    print(f"Frozen browser_exec OK: browser-harness {version}, helpers, CDP, daemon shutdown and refusals")


if getattr(sys, "frozen", False):
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() not in (ROOT, ROOT / "scripts")]
    from hermes_constants import socket_safe_tmpdir
    from websockets.sync.server import serve

    with tempfile.TemporaryDirectory(dir=socket_safe_tmpdir()) as home, serve(_serve_cdp, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        _check_browser_workers(home, f"ws://127.0.0.1:{server.socket.getsockname()[1]}")
modules = list(source_modules())
missing = [module for module in modules if not present(module)]
assert not missing, f"{len(missing)} first-party modules are not in the runtime: {missing}"
print(f"First-party modules OK: {len(modules)}")

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.backend import PersistenceStore
from persistence_assembly import open_persistence, profile_scope

TEXT = "会话历史搜索 session history"
with open_persistence(profile_scope(), eager=True) as store:
    absent = [name for name in inspect.get_annotations(PersistenceStore) if not hasattr(store, name)]
    assert not absent, f"repositories missing from the session store: {absent}"
    store.sessions.create(NewSession(session_id="runtime-smoke", source="cli"))
    store.messages.append("runtime-smoke", NewMessage(role="user", content=TEXT))
with open_persistence(profile_scope(), eager=True) as store:
    rows = store.messages.read_conversation("runtime-smoke")
    assert [row.content for row in rows] == [TEXT], rows
    assert store.search.search_messages("历史搜索"), "full-text search found nothing"
print("Session store OK: write, reopen, read, search")

from agent.i18n import t

# Without the bundled catalogs every CLI and gateway message shows its key instead of its text.
assert t("cli.session.exit_resume_hint", lang="zh") == "恢复此会话：", t("cli.session.exit_resume_hint", lang="zh")
print("Translations OK")

# [CN-fork] P-210: python-telegram-bot[webhooks] (and tornado) must ship frozen so Telegram is ready out of the box.
import importlib

for _tg_mod in (
    "telegram",
    "telegram.constants",
    "telegram.error",
    "telegram.ext",
    "telegram.ext._utils.webhookhandler",
    "telegram.request",
    "tornado",
    "tornado.httpserver",
    "tornado.web",
):
    importlib.import_module(_tg_mod)
import telegram
import tornado
from plugins.platforms.telegram.adapter import telegram_deps_present

assert telegram_deps_present() is True, "telegram_deps_present() returned False in frozen runtime"
print(f"Telegram SDK OK: python-telegram-bot {telegram.__version__}, tornado {tornado.version}")

# [CN-fork] P-210: cron create --script must scan scripts via the frozen `-m cron.script_reader` worker.
from cron.jobs import create_job, remove_job
from cron.lifecycle_guard import GatewayLifecycleBlocked, scan_gateway_lifecycle
from hermes_constants import get_hermes_home

scripts_dir = get_hermes_home() / "scripts"
scripts_dir.mkdir(parents=True, exist_ok=True)
safe_script = scripts_dir / "smoke_h193_safe.sh"
danger_script = scripts_dir / "smoke_h193_danger.sh"
safe_script.write_text("#!/bin/sh\necho h193-smoke-ok\n", encoding="utf-8")
danger_script.write_text("#!/bin/sh\nhermes gateway restart\n", encoding="utf-8")
try:
    assert scan_gateway_lifecycle(f"bash {safe_script.name}", cwd=str(scripts_dir)) == (False, None)
    assert scan_gateway_lifecycle(f"bash {danger_script.name}", cwd=str(scripts_dir)) == (True, None)
    job = create_job(prompt="smoke check", schedule="every 1h", script=safe_script.name)
    remove_job(job["id"])
    try:
        create_job(prompt="smoke check", schedule="every 1h", script=danger_script.name)
    except GatewayLifecycleBlocked as exc:
        assert "gateway lifecycle command" in str(exc), str(exc)
        assert "could not scan" not in str(exc), str(exc)
    else:
        raise AssertionError("dangerous cron script was not blocked by lifecycle_guard")
finally:
    safe_script.unlink(missing_ok=True)
    danger_script.unlink(missing_ok=True)
print("Frozen cron lifecycle_guard script reader OK")

# [CN-fork] P-215: optional-skills/ must ship frozen and list >=100 offline builtin skills with zero network.
import socket
from tools.skills_hub_official import OptionalSkillSource

_saved_socket = (socket.create_connection, socket.getaddrinfo, socket.socket.connect)


def _refuse_network(*_args, **_kwargs):
    raise OSError("network request while enumerating frozen optional-skills")


socket.create_connection = socket.getaddrinfo = _refuse_network  # ty: ignore[invalid-assignment]  -- deliberate offline stub, restored below
socket.socket.connect = _refuse_network  # ty: ignore[invalid-assignment]
try:
    _opt_source = OptionalSkillSource()
    if getattr(sys, "frozen", False) and (meipass := getattr(sys, "_MEIPASS", "")):
        _expected_opt = (Path(meipass) / "optional-skills").resolve()
        assert _opt_source._optional_dir.resolve() == _expected_opt, (
            f"optional-skills dir mismatch: {_opt_source._optional_dir} != {_expected_opt}"
        )
    _local_optional = _opt_source.list_local()
    _builtin_optional = [m for m in _local_optional if m.trust_level == "builtin"]
    assert len(_local_optional) >= 100, f"expected >=100 local optional skills, got {len(_local_optional)}"
    assert len(_builtin_optional) >= 100, (
        f"expected >=100 offline builtin optional skills, got {len(_builtin_optional)}"
    )
finally:
    socket.create_connection, socket.getaddrinfo, socket.socket.connect = _saved_socket
print(f"Frozen optional skills OK (offline): {len(_local_optional)} total, {len(_builtin_optional)} builtin")
