"""[CN-fork] P-203: Live M2 multi-install coexistence and single-process managed Gateway shutdown proof.

Verifies on real ``python -m gateway.run`` processes:
1. Two simultaneous installs on the same host — Install A (global CLI, shared lock dir)
   and Install B (Desktop managed, ``HERMES_DESKTOP_MANAGED=1``, isolated
   ``HERMES_GATEWAY_RUNTIME_DIR``, SAME shared ``HERMES_GATEWAY_LOCK_DIR``) — reach
   ``state == "ready"`` concurrently with distinct loopback origins and zero host-lock clash.
2. Cross-install IM bot-credential lock (``acquire_scoped_lock``) in the shared
   ``HERMES_GATEWAY_LOCK_DIR`` still enforces mutual exclusion across Install A and B.
3. ``POST /api/plugins/kanban/dispatch/freeze`` over originless ``X-Hermes-Gateway-Ticket``
   freezes the embedded Kanban dispatcher while Install B remains responsive.
4. Writing Install B's ``.gateway-planned-stop.json`` cleanly shuts down Install B
   (exit 0, control socket removed) without affecting Install A.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx

from gateway import kanban_watchers_common as kwc
from gateway.status import acquire_scoped_lock
from gateway.status_scoped_locks import release_scoped_lock
from tests.fixtures.child_env import hermes_child_env

ROOT = Path(__file__).resolve().parents[2]
_CHILD_ENV_KEYS = (
    "PATH",
    "LANG",
    "TZ",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "PATHEXT",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)


def _control(home: Path, verb: str, params: dict | None = None) -> dict:
    request = (
        json.dumps({"protocol": 1, "id": 1, "verb": verb, "params": params or {}}).encode() + b"\n"
    )
    if os.name == "nt":
        from gateway.runtime_bootstrap_windows import query_runtime_control

        raw = query_runtime_control(home, request, 2)
    else:
        from gateway.control_socket import resolve_client_socket_path

        sock_path = resolve_client_socket_path(home)
        if sock_path is None:
            raise FileNotFoundError("control socket absent")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(2)
            peer.connect(str(sock_path))
            peer.sendall(request)
            with peer.makefile("rb") as stream:
                raw = stream.readline()
    reply = json.loads(raw.split(b"\n", 1)[0])
    assert reply.get("ok"), reply
    return reply["result"]


def _wait_ready(home: Path, proc: subprocess.Popen, log, timeout_s: float = 90.0) -> dict:
    desc: dict = {}
    deadline = time.monotonic() + timeout_s
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            desc = _control(home, "identify")
            if desc.get("state") == "ready":
                return desc
        except (OSError, ValueError, AssertionError):
            pass
        time.sleep(0.1)
    log.flush()
    log.seek(0)
    raise AssertionError(f"gateway did not reach ready: desc={desc} rc={proc.poll()} log={log.read()[-3000:]}")


def _planned_stop(home: Path, proc: subprocess.Popen, desc: dict) -> int:
    from gateway.status import get_process_start_time

    pid = desc["pid"]
    marker = {
        "target_pid": pid,
        "target_start_time": get_process_start_time(pid),
        "stopper_pid": os.getpid(),
        "written_at": datetime.now(UTC).isoformat(),
    }
    (home / ".gateway-planned-stop.json").write_text(json.dumps(marker), encoding="utf-8")
    return proc.wait(timeout=90)


def test_kanban_dispatch_freeze_blocks_dispatch_allowed() -> None:
    kwc.reset_kanban_dispatch_freeze_for_tests()
    try:
        assert not kwc.is_kanban_dispatch_frozen()
        state = kwc.freeze_kanban_dispatch()
        assert state == {"frozen": True, "drained": True, "in_flight": 0}
        assert kwc.is_kanban_dispatch_frozen() is True
        assert kwc._kanban_dispatch_allowed() is False
        assert kwc.unfreeze_kanban_dispatch() is True
        assert kwc.is_kanban_dispatch_frozen() is False
    finally:
        kwc.reset_kanban_dispatch_freeze_for_tests()


def test_kanban_dispatch_freeze_drains_inflight_spawn_and_blocks_manual_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    from plugins.kanban.dashboard import plugin_api as kanban_api

    kwc.reset_kanban_dispatch_freeze_for_tests()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
    try:
        conn = kbc.connect()
        try:
            t1 = kb.create_task(conn, title="In-flight task", assignee="default")
            t2 = kb.create_task(conn, title="Blocked second task", assignee="default")
            kb.recompute_ready(conn)
        finally:
            conn.close()

        in_spawn = threading.Event()
        allow_spawn_finish = threading.Event()
        spawned_ids: list[str] = []

        def _slow_spawn(task, _workspace, board=None):
            spawned_ids.append(task.id)
            in_spawn.set()
            assert allow_spawn_finish.wait(timeout=10)
            return 424242

        tick_result: list[object] = []

        def _run_tick() -> None:
            c = kbc.connect()
            try:
                tick_result.append(kbd.dispatch_once(c, spawn_fn=_slow_spawn, max_spawn=4))
            finally:
                c.close()

        worker = threading.Thread(target=_run_tick, daemon=True)
        worker.start()
        assert in_spawn.wait(timeout=10)

        freeze_out: list[dict] = []

        def _run_freeze() -> None:
            freeze_out.append(kwc.freeze_kanban_dispatch(timeout_seconds=5.0))

        from tests.waiting import wait_until

        freezer = threading.Thread(target=_run_freeze, daemon=True)
        freezer.start()
        wait_until(kwc.is_kanban_dispatch_frozen, timeout=5, what="freeze engaged")
        # Freeze must wait while task 1 is still inside claim+spawn+_set_worker_pid.
        assert freezer.is_alive(), "freeze returned before in-flight spawn drained"

        allow_spawn_finish.set()
        freezer.join(timeout=10)
        worker.join(timeout=10)
        assert not freezer.is_alive() and not worker.is_alive()
        assert freeze_out == [{"frozen": True, "drained": True, "in_flight": 0}]
        # Task 1 completed its spawn + PID persist; task 2 was NOT claimed after freeze.
        assert spawned_ids == [t1], spawned_ids
        c_check = kbc.connect()
        try:
            row1 = c_check.execute("SELECT status, worker_pid FROM tasks WHERE id = ?", (t1,)).fetchone()
            row2 = c_check.execute("SELECT status, worker_pid FROM tasks WHERE id = ?", (t2,)).fetchone()
            assert row1["status"] == "running" and row1["worker_pid"] == 424242
            assert row2["status"] == "ready" and row2["worker_pid"] is None
        finally:
            c_check.close()

        # Manual POST /api/plugins/kanban/dispatch must reject while frozen.
        app_native = FastAPI()

        @app_native.middleware("http")
        async def _attach_principal(request, call_next):
            request.state.native_http_principal = {
                "profile_id": str(tmp_path),
                "purpose": "native-http",
                "capabilities": frozenset({"http:owner"}),
            }
            return await call_next(request)

        app_native.include_router(kanban_api.router, prefix="/api/plugins/kanban")
        client = TestClient(app_native)
        blocked = client.post("/api/plugins/kanban/dispatch")
        assert blocked.status_code == 409, blocked.text

        # Unfreeze restores dispatch (and requires native_http_principal).
        unfrozen = client.post("/api/plugins/kanban/dispatch/unfreeze")
        assert unfrozen.status_code == 200 and unfrozen.json() == {"ok": True, "frozen": False}
        assert not kwc.is_kanban_dispatch_frozen()
    finally:
        kwc.reset_kanban_dispatch_freeze_for_tests()


def test_kanban_dispatch_freeze_endpoint_requires_native_http_principal() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from plugins.kanban.dashboard import plugin_api as kanban_api

    kwc.reset_kanban_dispatch_freeze_for_tests()
    try:
        app_no_grant = FastAPI()
        app_no_grant.include_router(kanban_api.router, prefix="/api/plugins/kanban")
        client_no_grant = TestClient(app_no_grant)
        denied = client_no_grant.post("/api/plugins/kanban/dispatch/freeze")
        assert denied.status_code == 403, denied.text
        denied_unfreeze = client_no_grant.post("/api/plugins/kanban/dispatch/unfreeze")
        assert denied_unfreeze.status_code == 403, denied_unfreeze.text
        assert not kwc.is_kanban_dispatch_frozen()

        app_native = FastAPI()

        @app_native.middleware("http")
        async def _attach_principal(request, call_next):
            request.state.native_http_principal = {
                "profile_id": "/tmp/hermes-home",
                "purpose": "native-http",
                "capabilities": frozenset({"http:owner"}),
            }
            return await call_next(request)

        app_native.include_router(kanban_api.router, prefix="/api/plugins/kanban")
        client_native = TestClient(app_native)
        allowed = client_native.post("/api/plugins/kanban/dispatch/freeze")
        assert allowed.status_code == 200, allowed.text
        assert allowed.json() == {"ok": True, "frozen": True, "drained": True, "in_flight": 0}
        assert kwc.is_kanban_dispatch_frozen() is True
    finally:
        kwc.reset_kanban_dispatch_freeze_for_tests()


def test_m2_managed_tickets_probe_advertises_lifecycle_revision_1(monkeypatch, capsys) -> None:
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime_tickets as grt

    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    grt.cmd_gateway_tickets(SimpleNamespace(probe=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload["managed_lifecycle_revision"] >= 1
    assert "host_state_isolation_v1" in payload["managed_capabilities"]
    assert "kanban_dispatch_freeze_v1" in payload["managed_capabilities"]


def test_m2_multi_install_coexistence_shared_token_lock_and_kanban_freeze_live(
    tmp_path: Path, monkeypatch
) -> None:
    shared_lock_dir = tmp_path / "shared-locks"
    shared_lock_dir.mkdir(mode=0o700)

    cli_home = tmp_path / "cli-home"
    cli_user = tmp_path / "cli-user"
    cli_home.mkdir(mode=0o700)
    cli_user.mkdir()

    managed_root = tmp_path / "desktop-managed"
    managed_home = managed_root / "hermes-home"
    managed_runtime = managed_root / "gateway-runtime"
    managed_user = tmp_path / "desktop-user"
    managed_home.mkdir(parents=True, mode=0o700)
    managed_runtime.mkdir(parents=True, mode=0o700)
    managed_user.mkdir()

    cfg = {
        "gateway": {"multiplex_profiles": True},
        "model": {"provider": "custom", "default": "m2-model", "base_url": "http://127.0.0.1:1/v1"},
        "auxiliary": {"title_generation": {"enabled": False}},
    }
    (cli_home / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
    (managed_home / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")

    base_env = hermes_child_env(_CHILD_ENV_KEYS)
    cli_env = {
        **base_env,
        "HOME": str(cli_user),
        "USERPROFILE": str(cli_user),
        "HERMES_HOME": str(cli_home),
        "HERMES_GATEWAY_LOCK_DIR": str(shared_lock_dir),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    cli_env.pop("HERMES_GATEWAY_RUNTIME_DIR", None)

    managed_env = {
        **base_env,
        "HOME": str(managed_user),
        "USERPROFILE": str(managed_user),
        "HERMES_HOME": str(managed_home),
        "HERMES_GATEWAY_LOCK_DIR": str(shared_lock_dir),
        "HERMES_GATEWAY_RUNTIME_DIR": str(managed_runtime),
        "HERMES_DESKTOP_MANAGED": "1",
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }

    with (
        (tmp_path / "cli.log").open("w+", encoding="utf-8", errors="replace") as cli_log,
        (tmp_path / "managed.log").open("w+", encoding="utf-8", errors="replace") as managed_log,
    ):
        cli_proc = subprocess.Popen(
            [sys.executable, "-m", "gateway.run"],
            cwd=ROOT,
            env=cli_env,
            stdin=subprocess.DEVNULL,
            stdout=cli_log,
            stderr=subprocess.STDOUT,
        )
        managed_proc = None
        try:
            cli_desc = _wait_ready(cli_home, cli_proc, cli_log)

            managed_proc = subprocess.Popen(
                [sys.executable, "-m", "gateway.run"],
                cwd=ROOT,
                env=managed_env,
                stdin=subprocess.DEVNULL,
                stdout=managed_log,
                stderr=subprocess.STDOUT,
            )
            managed_desc = _wait_ready(managed_home, managed_proc, managed_log)

            # 1. Both live simultaneously with distinct instances, PIDs, and loopback origins
            assert cli_desc["instance_id"] != managed_desc["instance_id"]
            assert cli_desc["pid"] != managed_desc["pid"]
            assert cli_desc["api_origin"] != managed_desc["api_origin"]
            assert managed_desc.get("launch_supervisor") == "desktop"

            # 2. Shared bot-credential lock in HERMES_GATEWAY_LOCK_DIR remains mutually exclusive across processes
            monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(shared_lock_dir))
            acquired_a, holder_a = acquire_scoped_lock(
                "feishu", "bot-feishu-shared-token", metadata={"owner_kind": "process"}
            )
            assert acquired_a is True and holder_a is None
            try:
                contend = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import json; from gateway.status import acquire_scoped_lock; "
                            "ok, holder = acquire_scoped_lock('feishu', 'bot-feishu-shared-token', metadata={'owner_kind': 'process'}); "
                            "print(json.dumps({'ok': ok, 'holder_pid': (holder or {}).get('pid')}))"
                        ),
                    ],
                    cwd=ROOT,
                    env=managed_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=True,
                )
                contend_out = json.loads(contend.stdout.strip().splitlines()[-1])
                assert contend_out["ok"] is False and contend_out["holder_pid"] == os.getpid(), contend_out
            finally:
                release_scoped_lock("feishu", "bot-feishu-shared-token")

            # 3. Kanban dispatch freeze succeeds over originless X-Hermes-Gateway-Ticket
            ticket = _control(
                managed_home,
                "session-ticket",
                {
                    "profile_id": str(managed_home.resolve()),
                    "instance_id": managed_desc["instance_id"],
                    "purpose": "native-http",
                },
            )["ticket"]
            with httpx.Client(base_url=managed_desc["api_origin"], trust_env=False, timeout=20) as http:
                freeze_resp = http.post(
                    "/api/plugins/kanban/dispatch/freeze",
                    headers={"X-Hermes-Gateway-Ticket": ticket},
                )
                assert freeze_resp.status_code == 200, freeze_resp.text
                assert freeze_resp.json() == {
                    "ok": True,
                    "frozen": True,
                    "drained": True,
                    "in_flight": 0,
                }

            # 4. Planned stop cleanly stops managed Gateway without affecting CLI Gateway
            assert _planned_stop(managed_home, managed_proc, managed_desc) == 0
            assert cli_proc.poll() is None
            assert _control(cli_home, "identify")["instance_id"] == cli_desc["instance_id"]

            assert _planned_stop(cli_home, cli_proc, cli_desc) == 0
        finally:
            for proc in (managed_proc, cli_proc):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=20)


def test_status_active_agents_known_distinguishes_degraded_zero_from_live_zero() -> None:
    """[CN-fork] P-203 (#11): Running gateway with missing/corrupt active_agents degrades
    ``active_agents`` to 0 for legacy callers while setting ``active_agents_known=False``."""
    from hermes_cli.web_routers.status import _active_agents_known

    assert _active_agents_known(False, None) is True
    assert _active_agents_known(True, {"active_agents": 0}) is True
    assert _active_agents_known(True, {"active_agents": 3}) is True
    assert _active_agents_known(True, {"active_agents": "2"}) is True
    assert _active_agents_known(True, None) is False
    assert _active_agents_known(True, {}) is False
    assert _active_agents_known(True, {"active_agents": "corrupt"}) is False
    assert _active_agents_known(True, {"active_agents": True}) is False
    assert _active_agents_known(True, {"active_agents": -1}) is False
