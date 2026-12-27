"""[CN-fork] P-191 behavior tests for POST /api/shutdown and POST /api/gateway/wake."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from gateway.config import Platform
from hermes_cli import web_server, web_server_app
from hermes_cli.web_routers import ops
from tests.waiting import async_wait_until, wait_until


@pytest.fixture(autouse=True)
def _reset_ops_shutdown_and_wake_state(monkeypatch, _isolate_hermes_home):
    """Ensure every test starts with clean app.state and debounce state."""
    state = web_server.app.state
    prev = {
        "uvicorn_server": getattr(state, "uvicorn_server", None),
        "shutdown_event": getattr(state, "shutdown_event", None),
        "shutdown_requested": getattr(state, "shutdown_requested", False),
        "_shutdown_scheduled": getattr(state, "_shutdown_scheduled", False),
        "bound_host": getattr(state, "bound_host", None),
        "auth_required": getattr(state, "auth_required", False),
        "gateway_runner": getattr(state, "gateway_runner", None),
    }
    state.uvicorn_server = None
    state.shutdown_event = None
    state.shutdown_requested = False
    state._shutdown_scheduled = False
    state.bound_host = "127.0.0.1"
    state.auth_required = False
    state.gateway_runner = None
    with ops._WAKE_DEBOUNCE_LOCK:
        ops._WAKE_LAST_AT.clear()
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_DASHBOARD_SESSION_TOKEN", raising=False)
    yield
    with ops._WAKE_DEBOUNCE_LOCK:
        ops._WAKE_LAST_AT.clear()
    for key, value in prev.items():
        setattr(state, key, value)


def _local_client() -> TestClient:
    return TestClient(web_server.app, base_url="http://127.0.0.1")


def _auth_headers() -> dict[str, str]:
    return {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}


def _enable_desktop_owned(monkeypatch) -> None:
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", web_server._SESSION_TOKEN)


# ---------------------------------------------------------------------------
# POST /api/shutdown
# ---------------------------------------------------------------------------


def test_shutdown_requires_authentication():
    client = _local_client()
    resp_missing = client.post("/api/shutdown")
    assert resp_missing.status_code == 401

    resp_bad = client.post("/api/shutdown", headers={web_server._SESSION_HEADER_NAME: "wrong-token"})
    assert resp_bad.status_code == 401
    assert web_server.app.state.shutdown_requested is False


def test_shutdown_rejects_non_desktop_owned_backend(monkeypatch):
    fake_server = SimpleNamespace(should_exit=False)
    web_server.app.state.uvicorn_server = fake_server

    # Plain CLI dashboard (no HERMES_DESKTOP / session token env).
    client = _local_client()
    resp = client.post("/api/shutdown", headers=_auth_headers())
    assert resp.status_code == 403
    assert fake_server.should_exit is False
    assert web_server.app.state.shutdown_requested is False

    # Inherited HERMES_DESKTOP=1 alone (e.g. a user terminal inside Desktop) is still rejected.
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    resp_inherited = client.post("/api/shutdown", headers=_auth_headers())
    assert resp_inherited.status_code == 403
    assert fake_server.should_exit is False


@pytest.mark.asyncio
async def test_shutdown_rejects_non_loopback_peer_and_forwarded_headers(monkeypatch):
    _enable_desktop_owned(monkeypatch)
    fake_server = SimpleNamespace(should_exit=False)
    web_server.app.state.uvicorn_server = fake_server

    # Remote non-loopback peer (RFC 5737 TEST-NET-3) must be rejected even with valid token and desktop env.
    remote_transport = httpx.ASGITransport(app=web_server.app, client=("203.0.113.50", 54321))
    async with httpx.AsyncClient(transport=remote_transport, base_url="http://127.0.0.1") as client:
        resp_remote = await client.post("/api/shutdown", headers=_auth_headers())
    assert resp_remote.status_code == 403
    assert fake_server.should_exit is False

    # Proxied loopback peer carrying X-Forwarded-For or Forwarded must also be rejected.
    local_transport = httpx.ASGITransport(app=web_server.app, client=("127.0.0.1", 54321))
    async with httpx.AsyncClient(transport=local_transport, base_url="http://127.0.0.1") as client:
        resp_xff = await client.post(
            "/api/shutdown",
            headers={**_auth_headers(), "X-Forwarded-For": "203.0.113.10"},
        )
        resp_fwd = await client.post(
            "/api/shutdown",
            headers={**_auth_headers(), "Forwarded": "for=203.0.113.10"},
        )
    assert resp_xff.status_code == 403
    assert resp_fwd.status_code == 403
    assert fake_server.should_exit is False


def test_shutdown_rejects_non_loopback_bind_and_gateway_embedded(monkeypatch):
    _enable_desktop_owned(monkeypatch)
    fake_server = SimpleNamespace(should_exit=False)
    web_server.app.state.uvicorn_server = fake_server
    client = _local_client()

    # Non-loopback bind (0.0.0.0) must refuse.
    web_server.app.state.bound_host = "0.0.0.0"
    assert client.post("/api/shutdown", headers=_auth_headers()).status_code == 403
    assert fake_server.should_exit is False

    # Embedded inside the long-lived gateway process must refuse (gateway survives Desktop exit).
    web_server.app.state.bound_host = "127.0.0.1"
    web_server.app.state.gateway_runner = SimpleNamespace()
    assert client.post("/api/shutdown", headers=_auth_headers()).status_code == 403
    assert fake_server.should_exit is False


@pytest.mark.asyncio
async def test_shutdown_accepts_ipv6_loopback_and_bearer_auth(monkeypatch):
    _enable_desktop_owned(monkeypatch)
    fake_server = SimpleNamespace(should_exit=False)
    web_server.app.state.uvicorn_server = fake_server

    transport = httpx.ASGITransport(app=web_server.app, client=("::1", 54321))
    async with httpx.AsyncClient(transport=transport, base_url="http://[::1]") as client:
        resp = await client.post(
            "/api/shutdown",
            headers={"Authorization": f"Bearer {web_server._SESSION_TOKEN}"},
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "shutting_down": True}
    await async_wait_until(lambda: fake_server.should_exit, timeout=2.0)
    assert fake_server.should_exit is True


def test_shutdown_sets_should_exit_and_triggers_lifespan_flush_and_db_close(monkeypatch, tmp_path):
    _enable_desktop_owned(monkeypatch)
    fake_server = SimpleNamespace(should_exit=False)
    cleanup_calls: list[str] = []
    real_flush_and_close = web_server_app._flush_and_close_state_stores

    def _spy_flush_and_close() -> None:
        cleanup_calls.append("flush_and_close")
        real_flush_and_close()

    monkeypatch.setattr(web_server_app, "_flush_and_close_state_stores", _spy_flush_and_close)
    # Stub heavy background threads inside standalone_lifespan so the test is fast and hermetic.
    monkeypatch.setattr(web_server, "_eager_reconcile_own_session_db", lambda: None)
    monkeypatch.setattr(web_server, "_warm_gateway_module", lambda: None)
    monkeypatch.setattr(web_server_app, "_warm_platform_registry", lambda: None)
    monkeypatch.setattr(web_server, "_start_desktop_cron_ticker", lambda stop_event: None)

    from persistence.sqlite import _registry as sqlite_registry

    holder = sqlite_registry.acquire(tmp_path / "state.db")
    assert holder._conn is not None

    with _local_client() as client:
        web_server.app.state.uvicorn_server = fake_server
        resp1 = client.post("/api/shutdown", headers=_auth_headers())
        assert resp1.status_code == 200
        assert resp1.json() == {"ok": True, "shutting_down": True}

        # Idempotent second call while shutdown is already scheduled.
        resp2 = client.post("/api/shutdown", headers=_auth_headers())
        assert resp2.status_code == 200
        assert resp2.json() == {"ok": True, "shutting_down": True}

        wait_until(lambda: fake_server.should_exit, timeout=2.0)
        assert fake_server.should_exit is True

    # Exiting the lifespan after POST /api/shutdown must flush and close shared SQLite stores.
    assert cleanup_calls == ["flush_and_close"]
    assert holder._conn is None
    assert sqlite_registry.close_all() == 0


def test_shutdown_falls_back_to_shutdown_event_when_no_uvicorn_server(monkeypatch):
    _enable_desktop_owned(monkeypatch)
    monkeypatch.setattr(web_server, "_eager_reconcile_own_session_db", lambda: None)
    monkeypatch.setattr(web_server, "_warm_gateway_module", lambda: None)
    monkeypatch.setattr(web_server_app, "_warm_platform_registry", lambda: None)
    monkeypatch.setattr(web_server, "_start_desktop_cron_ticker", lambda stop_event: None)
    shutdown_event = threading.Event()

    with _local_client() as client:
        web_server.app.state.uvicorn_server = None
        web_server.app.state.shutdown_event = shutdown_event
        resp = client.post("/api/shutdown", headers=_auth_headers())
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "shutting_down": True}
        assert shutdown_event.wait(timeout=2.0)


def test_normal_lifespan_exit_without_shutdown_skips_store_close(monkeypatch):
    cleanup_calls: list[str] = []
    monkeypatch.setattr(web_server_app, "_flush_and_close_state_stores", lambda: cleanup_calls.append("called"))
    monkeypatch.setattr(web_server, "_eager_reconcile_own_session_db", lambda: None)
    monkeypatch.setattr(web_server, "_warm_gateway_module", lambda: None)
    monkeypatch.setattr(web_server_app, "_warm_platform_registry", lambda: None)

    with _local_client():
        pass

    assert cleanup_calls == []


# ---------------------------------------------------------------------------
# POST /api/gateway/wake
# ---------------------------------------------------------------------------


def test_gateway_wake_requires_authentication():
    client = _local_client()
    assert client.post("/api/gateway/wake").status_code == 401
    assert client.post("/api/gateway/wake", headers={web_server._SESSION_HEADER_NAME: "bad"}).status_code == 401


def test_gateway_wake_returns_gateway_running_false_when_none_running(monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "_resolve_wake_gateway_home", lambda _profile: tmp_path)
    calls: list[object] = []

    def _unreachable(home, *, timeout=8.0):
        calls.append(home)
        return None, False

    monkeypatch.setattr("gateway.control_socket.wake_gateway_checked", _unreachable)
    client = _local_client()

    resp1 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp1.status_code == 200
    assert resp1.json() == {"ok": True, "gateway_running": False}

    # No-gateway responses must NOT arm debounce, so a gateway started immediately after can be woken.
    resp2 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp2.status_code == 200
    assert resp2.json() == {"ok": True, "gateway_running": False}
    assert len(calls) == 2


def test_gateway_wake_control_socket_and_debounce(monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "_resolve_wake_gateway_home", lambda _profile: tmp_path)
    calls: list[object] = []

    def _wake_ok(home, *, timeout=8.0):
        calls.append(home)
        return (
            {
                "ok": True,
                "gateway_running": True,
                "debounced": False,
                "probed": ["feishu", "qqbot"],
                "reconnected": ["qqbot"],
                "backoff_reset": ["dingtalk"],
                "pid": 4321,
            },
            True,
        )

    monkeypatch.setattr("gateway.control_socket.wake_gateway_checked", _wake_ok)
    client = _local_client()

    resp1 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["ok"] is True
    assert body1["gateway_running"] is True
    assert body1["debounced"] is False
    assert body1["mode"] == "control_socket"
    assert body1["probed"] == ["feishu", "qqbot"]
    assert body1["reconnected"] == ["qqbot"]
    assert body1["backoff_reset"] == ["dingtalk"]
    assert len(calls) == 1

    # Immediate repeat within 2s is debounced without re-querying the control socket.
    resp2 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp2.status_code == 200
    assert resp2.json() == {"ok": True, "debounced": True, "gateway_running": True}
    assert len(calls) == 1

    # Simulate 2s+ elapsed without wall-clock sleep.
    with ops._WAKE_DEBOUNCE_LOCK:
        for key in list(ops._WAKE_LAST_AT):
            ops._WAKE_LAST_AT[key] -= ops._WAKE_DEBOUNCE_SECONDS + 1.0

    resp3 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp3.status_code == 200
    assert resp3.json()["debounced"] is False
    assert len(calls) == 2


def test_gateway_wake_older_gateway_without_wake_verb(monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "_resolve_wake_gateway_home", lambda _profile: tmp_path)
    monkeypatch.setattr("gateway.control_socket.wake_gateway_checked", lambda home, *, timeout=8.0: (None, True))
    client = _local_client()

    resp = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "gateway_running": True,
        "debounced": False,
        "supported": False,
        "mode": "control_socket",
    }


def test_gateway_wake_in_process_runner_and_debounce():
    woken_adapters: list[str] = []

    class _WakeAdapter:
        is_connected = True
        send_path_degraded = False
        has_fatal_error = False
        fatal_error_retryable = True

        async def on_system_wake(self) -> bool:
            woken_adapters.append("feishu")
            return True

    failed_entry = {"attempts": 4, "next_retry": 999999.0, "paused": False}
    watcher_ensured = []
    runner = SimpleNamespace(
        adapters={Platform.TELEGRAM: _WakeAdapter()},
        _profile_adapters={},
        _failed_platforms={Platform.SLACK: failed_entry},
        _profile_failed_platforms={},
        _ensure_reconnect_watcher_running=lambda: watcher_ensured.append(True),
    )
    web_server.app.state.gateway_runner = runner
    client = _local_client()

    resp1 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["ok"] is True
    assert body1["gateway_running"] is True
    assert body1["debounced"] is False
    assert body1["mode"] == "in_process"
    assert body1["probed"] == ["telegram"]
    assert body1["reconnected"] == ["telegram"]
    assert body1["backoff_reset"] == ["slack"]
    assert failed_entry["attempts"] == 0
    assert failed_entry["next_retry"] == 0.0
    assert failed_entry["retry_now"] is True
    assert watcher_ensured == [True]
    assert woken_adapters == ["feishu"]

    # Immediate repeat within 2s is debounced cleanly.
    resp2 = client.post("/api/gateway/wake", headers=_auth_headers())
    assert resp2.status_code == 200
    assert resp2.json() == {"ok": True, "debounced": True, "gateway_running": True}
    assert woken_adapters == ["feishu"]


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_gateway_wake_over_real_posix_control_socket(monkeypatch, tmp_path):
    """End-to-end wire test: POST /api/gateway/wake -> Unix control socket -> wake_gateway_verb."""
    from gateway.control_socket import GatewayControlServer
    from gateway.run_wake import wake_gateway_verb

    woke = []

    class _Adapter:
        is_connected = False
        send_path_degraded = True
        has_fatal_error = False
        fatal_error_retryable = True

        async def _force_reconnect(self) -> None:
            woke.append("qqbot")

    runner = SimpleNamespace(
        adapters={Platform.SIGNAL: _Adapter()},
        _profile_adapters={},
        _failed_platforms={},
        _profile_failed_platforms={},
    )
    loop = asyncio.get_running_loop()
    server = GatewayControlServer(home=tmp_path, verb_handlers={"wake": wake_gateway_verb(runner, loop)})
    assert await server.start() is True
    try:
        monkeypatch.setattr(ops, "_resolve_wake_gateway_home", lambda _profile: tmp_path)
        transport = httpx.ASGITransport(app=web_server.app, client=("127.0.0.1", 55555))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            resp = await client.post("/api/gateway/wake", headers=_auth_headers())
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["gateway_running"] is True
        assert body["debounced"] is False
        assert body["mode"] == "control_socket"
        assert body["probed"] == ["signal"]
        assert body["reconnected"] == ["signal"]
        assert woke == ["qqbot"]
    finally:
        await server.stop()
