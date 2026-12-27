"""[CN-fork] P-201: Managed host-ownership state vs shared IM credential lock isolation."""

from __future__ import annotations

from pathlib import Path

from gateway import host_rendezvous as hr
from gateway import status as gs
from gateway.status_scoped_locks import release_scoped_lock
from hermes_cli import kanban_worker_env, profile_env, update_restart_recovery


def test_host_state_dir_isolates_under_gateway_runtime_dir_while_keeping_token_locks_shared(
    tmp_path: Path, monkeypatch
) -> None:
    shared_locks = tmp_path / "shared-gateway-locks"
    managed_runtime = tmp_path / "managed-runtime"
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(shared_locks))
    monkeypatch.setenv("HERMES_GATEWAY_RUNTIME_DIR", str(managed_runtime))

    expected_host_state = managed_runtime / "host-state"
    assert gs._get_lock_dir() == shared_locks
    assert hr.host_state_dir() == expected_host_state
    assert Path(update_restart_recovery._host_state_dir()) == expected_host_state

    # Managed host lock lands under managed_runtime/host-state and does NOT block
    # a global CLI (no HERMES_GATEWAY_RUNTIME_DIR) from holding its own host lock.
    outcome_managed, err_managed = hr.claim_host_lock(hr.ROLE_GATEWAY)
    assert outcome_managed == hr.HostLockOutcome.ACQUIRED, err_managed
    assert (expected_host_state / "host-gateway.lock").is_file()

    # Bot credential lock still lands in the shared directory visible to global CLI.
    acquired, owner_pid = gs.acquire_scoped_lock("feishu", "app:demo-secret")
    assert acquired is True
    assert owner_pid is None
    assert any(shared_locks.glob("*.lock"))

    try:
        monkeypatch.delenv("HERMES_GATEWAY_RUNTIME_DIR", raising=False)
        assert hr.host_state_dir() == shared_locks
        assert Path(update_restart_recovery._host_state_dir()) == shared_locks
        outcome_cli, err_cli = hr.claim_host_lock(hr.ROLE_GATEWAY)
        assert outcome_cli == hr.HostLockOutcome.ACQUIRED, err_cli
        assert (shared_locks / "host-gateway.lock").is_file()
    finally:
        release_scoped_lock("feishu", "app:demo-secret")
        monkeypatch.delenv("HERMES_GATEWAY_RUNTIME_DIR", raising=False)
        hr.release_host_lock(hr.ROLE_GATEWAY)
        monkeypatch.setenv("HERMES_GATEWAY_RUNTIME_DIR", str(managed_runtime))
        hr.release_host_lock(hr.ROLE_GATEWAY)


def test_profile_and_kanban_worker_env_preserve_gateway_runtime_dir(
    tmp_path: Path, monkeypatch
) -> None:
    managed_runtime = str(tmp_path / "managed-runtime")
    assignee_home = tmp_path / "profiles" / "worker"
    assignee_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_GATEWAY_RUNTIME_DIR", managed_runtime)

    assert profile_env.is_global_env("HERMES_GATEWAY_RUNTIME_DIR") is True
    env = kanban_worker_env.worker_client_env(
        {"HERMES_GATEWAY_RUNTIME_DIR": managed_runtime, "HERMES_GATEWAY_LOCK_DIR": str(tmp_path / "locks")},
        assignee_home,
    )
    assert env.get("HERMES_GATEWAY_RUNTIME_DIR") == managed_runtime


def test_managed_launch_env_ignores_dotenv_yolo_and_isolation_overrides(
    tmp_path: Path, monkeypatch
) -> None:
    """[CN-fork] P-201 (#3): Real dotenv loader must preserve managed launch invariants and strip YOLO."""
    import json
    import os
    import subprocess
    import sys

    home = tmp_path / "managed-home"
    home.mkdir()
    runtime_dir = tmp_path / "managed-runtime"
    lock_dir = tmp_path / "shared-locks"
    webapp_dist = tmp_path / "managed-webapp-dist"
    update_registry = tmp_path / "managed-update-registry.json"
    (home / ".env").write_text(
        "\n".join(
            [
                "HERMES_YOLO_MODE=1",
                "HERMES_DESKTOP_MANAGED=0",
                "GATEWAY_MULTIPLEX_PROFILES=0",
                f"HERMES_GATEWAY_RUNTIME_DIR={tmp_path / 'hijack-runtime'}",
                f"HERMES_GATEWAY_LOCK_DIR={tmp_path / 'hijack-locks'}",
                f"HERMES_WEBAPP_DIST={tmp_path / 'hijack-webapp-dist'}",
                f"HERMES_DESKTOP_UPDATE_REGISTRY={tmp_path / 'hijack-registry.json'}",
                "ORDINARY_CUSTOM_VAR=kept",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update(
        {
            "HERMES_HOME": str(home),
            "HERMES_DESKTOP_MANAGED": "1",
            "GATEWAY_MULTIPLEX_PROFILES": "1",
            "HERMES_GATEWAY_RUNTIME_DIR": str(runtime_dir),
            "HERMES_GATEWAY_LOCK_DIR": str(lock_dir),
            "HERMES_WEBAPP_DIST": str(webapp_dist),
            "HERMES_DESKTOP_UPDATE_REGISTRY": str(update_registry),
            "HERMES_YOLO_MODE": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        }
    )
    code = (
        "import json, os; "
        "from hermes_cli.env_loader import load_hermes_dotenv; "
        "load_hermes_dotenv(); "
        "import approval.gate as gate; "
        "assert hasattr(gate, '_YOLO_MODE_FROZEN'); "
        "print(json.dumps({"
        "'yolo_env': os.environ.get('HERMES_YOLO_MODE'), "
        "'gate_yolo_frozen': bool(gate._YOLO_MODE_FROZEN), "
        "'managed': os.environ.get('HERMES_DESKTOP_MANAGED'), "
        "'multiplex': os.environ.get('GATEWAY_MULTIPLEX_PROFILES'), "
        "'runtime_dir': os.environ.get('HERMES_GATEWAY_RUNTIME_DIR'), "
        "'lock_dir': os.environ.get('HERMES_GATEWAY_LOCK_DIR'), "
        "'webapp_dist': os.environ.get('HERMES_WEBAPP_DIST'), "
        "'update_registry': os.environ.get('HERMES_DESKTOP_UPDATE_REGISTRY'), "
        "'ordinary': os.environ.get('ORDINARY_CUSTOM_VAR'), "
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["yolo_env"] is None
    assert data["gate_yolo_frozen"] is False
    assert data["managed"] == "1"
    assert data["multiplex"] == "1"
    assert data["runtime_dir"] == str(runtime_dir)
    assert data["lock_dir"] == str(lock_dir)
    assert data["webapp_dist"] == str(webapp_dist)
    assert data["update_registry"] == str(update_registry)
    assert data["ordinary"] == "kept"


def test_gateway_tickets_probe_advertises_managed_capabilities_only_when_managed(
    tmp_path: Path,
) -> None:
    """[CN-fork] P-201 (#6): --probe stays upstream-identical unless HERMES_DESKTOP_MANAGED=1."""
    import json
    import os
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    base_env = os.environ.copy()
    base_env["HERMES_HOME"] = str(tmp_path / "home")
    base_env["PYTHONPATH"] = str(repo_root)
    base_env.pop("HERMES_DESKTOP_MANAGED", None)

    plain = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "gateway", "tickets", "--probe"],
        cwd=str(repo_root),
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    plain_payload = json.loads(plain.stdout)
    assert "managed_lifecycle_revision" not in plain_payload
    assert "managed_capabilities" not in plain_payload

    managed_env = {**base_env, "HERMES_DESKTOP_MANAGED": "1"}
    managed = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "gateway", "tickets", "--probe"],
        cwd=str(repo_root),
        env=managed_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    managed_payload = json.loads(managed.stdout)
    assert isinstance(managed_payload.get("managed_lifecycle_revision"), int)
    assert "host_state_isolation_v1" in managed_payload.get("managed_capabilities", [])


def test_concurrent_scoped_lock_first_acquire_and_stale_recovery_have_single_winner(
    tmp_path: Path,
) -> None:
    """[CN-fork] P-201 (#8): Multi-process simultaneous first acquisition and stale recovery produce 1 winner."""
    import json
    import os
    import subprocess
    import sys
    import time

    repo_root = Path(__file__).resolve().parents[2]
    lock_dir = tmp_path / "shared-locks"
    lock_dir.mkdir()
    barrier_file = tmp_path / "go"

    from tests.waiting import wait_until

    worker_code = "\n".join(
        [
            "import json, os, pathlib, sys, time",
            "from gateway import status as gs",
            "from gateway.status_scoped_locks import release_scoped_lock",
            "barrier = pathlib.Path(sys.argv[1])",
            "ready = pathlib.Path(sys.argv[2])",
            "ready.write_text('1', encoding='utf-8')",
            "while not barrier.exists():",
            "    time.sleep(0.005)",
            "ok, owner = gs.acquire_scoped_lock('feishu', 'race-bot-token', {'owner_kind': 'process'})",
            "time.sleep(0.25 if ok else 0.05)",
            "print(json.dumps({'pid': os.getpid(), 'ok': ok, 'owner_pid': (owner or {}).get('pid')}))",
            "sys.stdout.flush()",
            "if ok:",
            "    release_scoped_lock('feishu', 'race-bot-token')",
        ]
    )

    def _run_race() -> list[dict]:
        if barrier_file.exists():
            barrier_file.unlink()
        ready_files = []
        procs = []
        for idx in range(4):
            home = tmp_path / f"home-{idx}"
            home.mkdir(exist_ok=True)
            ready_file = tmp_path / f"ready-{idx}"
            ready_file.unlink(missing_ok=True)
            ready_files.append(ready_file)
            env = os.environ.copy()
            env.update(
                {
                    "HERMES_HOME": str(home),
                    "HERMES_GATEWAY_LOCK_DIR": str(lock_dir),
                    "PYTHONPATH": str(repo_root),
                }
            )
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(barrier_file), str(ready_file)],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        wait_until(lambda: all(rf.exists() for rf in ready_files), timeout=15, what="workers ready")
        barrier_file.write_text("go", encoding="utf-8")
        results = []
        for p in procs:
            out, err = p.communicate(timeout=30)
            assert p.returncode == 0, err
            results.append(json.loads(out.strip().splitlines()[-1]))
        return results

    # Round 1: simultaneous first acquisition (empty dir)
    first_round = _run_race()
    winners = [r for r in first_round if r["ok"]]
    assert len(winners) == 1, f"expected 1 winner, got {first_round}"

    # Round 2: simultaneous stale-record recovery (dead PID in lock file)
    lock_path = gs._get_scope_lock_path("feishu", "race-bot-token")
    stale_path = lock_dir / lock_path.name
    stale_path.write_text(
        json.dumps({"pid": 999_999_999, "scope": "feishu", "identity_hash": "x", "metadata": {"owner_kind": "process"}}),
        encoding="utf-8",
    )
    stale_round = _run_race()
    stale_winners = [r for r in stale_round if r["ok"]]
    assert len(stale_winners) == 1, f"expected 1 stale-recovery winner, got {stale_round}"


def test_scoped_lock_waits_for_fresh_legacy_empty_file_and_publishes_atomically(
    tmp_path: Path, monkeypatch
) -> None:
    """[CN-fork] P-201 (#8): Mixed-version safety — fresh 0-byte legacy O_EXCL claims are retried
    rather than unlinked mid-write, and _write_json_excl publishes full JSON atomically via hardlink."""
    import json
    import os
    import threading
    import time
    from gateway import status as gs

    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    lock_path = gs._get_scope_lock_path("telegram", "bot-mixed-version")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")

    foreign_pid = os.getppid() if os.getppid() != os.getpid() else os.getpid() + 99999
    live_record = {
        **gs._build_pid_record(),
        "pid": foreign_pid,
        "scope": "telegram",
        "metadata": {"owner_kind": "process"},
    }

    def _finish_legacy_write() -> None:
        time.sleep(0.08)  # health: allow HX013 -- simulates slow legacy O_EXCL writer populating empty lock file
        lock_path.write_text(json.dumps(live_record), encoding="utf-8")

    monkeypatch.setattr(
        "gateway.status_scoped_locks._scoped_lock_record_is_stale",
        lambda _rec, _pid: False,
    )
    worker = threading.Thread(target=_finish_legacy_write)
    worker.start()
    try:
        acquired, holder = gs.acquire_scoped_lock("telegram", "bot-mixed-version")
    finally:
        worker.join()

    assert acquired is False
    assert holder is not None and holder["pid"] == foreign_pid

    target = tmp_path / "excl.lock"
    gs._write_json_excl(target, {"pid": 123})
    assert json.loads(target.read_text(encoding="utf-8")) == {"pid": 123}
    try:
        gs._write_json_excl(target, {"pid": 456})
        raise AssertionError("expected FileExistsError on duplicate exclusive publish")
    except FileExistsError:
        pass
    assert json.loads(target.read_text(encoding="utf-8")) == {"pid": 123}
