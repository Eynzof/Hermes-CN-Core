"""M3 Web Access Basic Auth, port collision, Desktop-managed restart handoff, and revocation contracts."""

from __future__ import annotations

import socket

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    from tests.hermes_cli.native_gateway_client import native_desktop_client

    return native_desktop_client(monkeypatch)


@pytest.fixture()
def restarts(monkeypatch):
    import hermes_cli.web_server_gateway as gw

    calls: list[str] = []

    def _restart(profile, *, what, label):
        calls.append(what)
        return {"restart_started": True}

    monkeypatch.setattr(gw, "_restart_gateway_after", _restart)
    return calls


@pytest.fixture()
def no_nous(monkeypatch):
    """Simulate a China LAN install with no Nous account and forbid any Portal registration calls."""
    from hermes_cli import webapp_access

    portal_calls: list[str] = []
    monkeypatch.setattr(webapp_access, "nous_signed_in", lambda: False)
    monkeypatch.setattr(
        webapp_access,
        "_register_nous_sign_in",
        lambda cb, **_kw: portal_calls.append(cb),
    )
    monkeypatch.setattr(webapp_access, "lan_address", lambda: "192.168.10.22")
    return portal_calls


@pytest.fixture(autouse=True)
def builds(monkeypatch):
    from hermes_cli import webapp

    def prepare(project_root, **_options):
        return webapp.webapp_dist_dir(project_root)

    monkeypatch.setattr(webapp, "prepare_webapp_renderer", prepare)


def _config() -> dict:
    from hermes_cli.config import load_config

    return load_config()


def test_basic_auth_lan_fails_closed_without_password_and_never_calls_nous(client, restarts, no_nous):
    resp = client.post(
        "/api/webapp-access/start",
        json={"mode": "lan", "auth_mode": "basic"},
    )
    assert resp.status_code == 400
    assert "password" in resp.json()["detail"].lower()
    assert no_nous == []
    assert restarts == []
    assert not _config().get("webapp", {}).get("enabled")


def test_basic_auth_password_then_lan_and_public_start_without_nous(client, restarts, no_nous):
    set_pw = client.post(
        "/api/webapp-access/password",
        json={"username": "admin", "password": "cn-lan-password-123"},
    )
    assert set_pw.status_code == 200, set_pw.text
    pw_payload = set_pw.json()
    assert pw_payload["ok"] is True
    assert pw_payload["basic_auth_configured"] is True
    assert pw_payload["basic_auth_username"] == "admin"
    assert "cn-lan-password-123" not in set_pw.text
    basic_cfg = (_config().get("dashboard") or {}).get("basic_auth") or {}
    assert basic_cfg.get("password") == ""
    assert str(basic_cfg.get("password_hash") or "").startswith("scrypt$")
    assert basic_cfg.get("secret")

    start_lan = client.post(
        "/api/webapp-access/start",
        json={"mode": "lan", "auth_mode": "basic"},
    )
    assert start_lan.status_code == 200, start_lan.text
    assert no_nous == []
    assert _config()["webapp"]["enabled"] is True
    assert _config()["webapp"]["host"] == "0.0.0.0"
    assert start_lan.json()["basic_auth_configured"] is True

    start_pub = client.post(
        "/api/webapp-access/start",
        json={
            "mode": "public",
            "public_url": "https://hermes.example.cn",
            "auth_mode": "basic",
        },
    )
    assert start_pub.status_code == 200, start_pub.text
    assert no_nous == []
    assert _config()["webapp"]["host"] == "127.0.0.1"
    assert _config()["webapp"]["public_url"] == "https://hermes.example.cn"
    assert restarts == ["turning on Web Access", "turning on Web Access"]


def test_inline_password_invalid_url_writes_nothing(client, restarts, no_nous):
    resp = client.post(
        "/api/webapp-access/start",
        json={
            "mode": "public",
            "public_url": "http://127.0.0.1:9120",
            "auth_mode": "basic",
            "username": "admin",
            "password": "should-not-be-written",
        },
    )
    assert resp.status_code == 400
    assert no_nous == []
    assert restarts == []
    assert not ((_config().get("dashboard") or {}).get("basic_auth") or {}).get("password_hash")
    assert not _config().get("webapp", {}).get("enabled")


def test_desktop_managed_probes_non_9120_port_and_defers_restart_to_desktop(
    client, restarts, no_nous, monkeypatch
):
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    resp = client.post(
        "/api/webapp-access/start",
        json={
            "mode": "lan",
            "auth_mode": "basic",
            "username": "operator",
            "password": "managed-secret-password",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["managed_by_desktop"] is True
    assert body["restart_started"] is False
    assert body["restart_required"] is True
    assert body["port"] >= 9121
    assert _config()["webapp"]["port"] == body["port"]
    assert restarts == []
    assert no_nous == []


def test_preferred_port_conflict_surfaces_clear_400(client, restarts, no_nous):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("0.0.0.0", 0))
        holder.listen(1)
        busy_port = holder.getsockname()[1]

        resp = client.post(
            "/api/webapp-access/start",
            json={
                "mode": "lan",
                "auth_mode": "basic",
                "port": busy_port,
                "username": "admin",
                "password": "valid-password",
            },
        )
        assert resp.status_code == 400
        assert str(busy_port) in resp.json()["detail"]
        assert restarts == []
        assert not _config().get("webapp", {}).get("enabled")


def test_wildcard_lan_probe_detects_loopback_port_conflict(client, restarts, no_nous):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        busy_port = holder.getsockname()[1]

        resp = client.post(
            "/api/webapp-access/start",
            json={
                "mode": "lan",
                "auth_mode": "basic",
                "port": busy_port,
                "username": "admin",
                "password": "valid-password",
            },
        )
        assert resp.status_code == 400, resp.text
        assert str(busy_port) in resp.json()["detail"]
        assert restarts == []
        assert not _config().get("webapp", {}).get("enabled")


def test_reset_disables_webapp_wipes_hash_and_rotates_signing_secret(client, restarts, no_nous, monkeypatch):
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    assert client.post(
        "/api/webapp-access/start",
        json={
            "mode": "lan",
            "auth_mode": "basic",
            "username": "admin",
            "password": "initial-password",
        },
    ).status_code == 200
    old_secret = _config()["dashboard"]["basic_auth"]["secret"]
    assert old_secret

    reset = client.post("/api/webapp-access/reset", json={"skip_restart": True})
    assert reset.status_code == 200, reset.text
    body = reset.json()
    assert body["ok"] is True
    assert body["enabled"] is False
    assert body["basic_auth_configured"] is False
    assert body["revoked"]["signed_out"] is True
    assert body["restart_required"] is True

    basic_after = _config()["dashboard"]["basic_auth"]
    assert basic_after["password_hash"] == ""
    assert basic_after["password"] == ""
    assert basic_after["secret"] and basic_after["secret"] != old_secret


def test_signed_in_lan_browser_cannot_call_new_web_access_endpoints(monkeypatch, no_nous):
    import plugins.dashboard_auth.basic as basic_plugin
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from hermes_cli.dashboard_auth.routes import _reset_password_rate_limit

    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)
    for key, value in (
        ("bound_host", "0.0.0.0"),
        ("bound_port", 9125),
        ("auth_required", True),
        ("trusted_public_hosts", frozenset()),
        ("ui_surface", "webapp"),
        ("listener_public_url", ""),
    ):
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    clear_providers()
    register_provider(
        basic_plugin.BasicAuthProvider(
            username="admin",
            password_hash=basic_plugin.hash_password("hunter2"),
            secret=b"s" * 32,
        )
    )
    _reset_password_rate_limit()
    try:
        browser = TestClient(web_server.app, base_url="http://192.168.10.22:9125")
        login = browser.post(
            "/auth/password-login",
            json={"provider": "basic", "username": "admin", "password": "hunter2"},
        )
        assert login.status_code == 200
        headers = {"Origin": "http://192.168.10.22:9125", "Sec-Fetch-Site": "same-origin"}
        assert browser.post(
            "/api/webapp-access/password",
            json={"username": "evil", "password": "pw"},
            headers=headers,
        ).status_code == 403
        assert browser.post("/api/webapp-access/sign-out", headers=headers).status_code == 403
        assert browser.post("/api/webapp-access/reset", headers=headers).status_code == 403
    finally:
        clear_providers()


def test_serves_config_verifies_auth_required_and_expected_provider():
    from hermes_cli.webapp_access import serves_config

    base_status = {
        "enabled": True,
        "mode": "lan",
        "port": 9121,
        "gateway": {
            "state": "serving",
            "url": "http://127.0.0.1:9121",
            "auth_required": True,
            "auth_providers": ["basic"],
            "auth_verified": True,
        },
    }
    assert serves_config(base_status, expected_auth_mode="basic") is True
    assert serves_config(base_status, expected_auth_mode="nous") is False

    unauthenticated = {
        **base_status,
        "gateway": {**base_status["gateway"], "auth_required": False},
    }
    assert serves_config(unauthenticated, expected_auth_mode="basic") is False

    # Missing auth fields or failed webapp-auth-status probe must fail closed (#12).
    missing_auth = {
        **base_status,
        "gateway": {"state": "serving", "url": "http://127.0.0.1:9121"},
    }
    assert serves_config(missing_auth, expected_auth_mode="basic") is False

    unverified = {
        **base_status,
        "gateway": {"state": "serving", "url": "http://127.0.0.1:9121", "auth_verified": False},
    }
    assert serves_config(unverified) is False
    assert serves_config(unverified, expected_auth_mode="basic") is False


def test_gateway_state_distinguishes_unknown_from_stopped_and_marks_unverified_auth(monkeypatch, tmp_path):
    from hermes_cli import webapp_access, webapp_launcher

    def _unreachable(_home, _verb, params=None):
        raise webapp_launcher.GatewayUnreachable("timeout")

    monkeypatch.setattr(webapp_launcher, "_control", _unreachable)
    monkeypatch.setattr(webapp_launcher, "_gateway_state", lambda _home: "ready")
    live_unreachable = webapp_access._gateway_state(tmp_path)
    assert live_unreachable["state"] == "unknown", live_unreachable

    monkeypatch.setattr(webapp_launcher, "_gateway_state", lambda _home: "absent")
    absent_state = webapp_access._gateway_state(tmp_path)
    assert absent_state["state"] == "stopped", absent_state

    def _serving_without_auth(_home, verb, params=None):
        if verb == "webapp-status":
            return {"ok": True, "result": {"state": "serving", "url": "http://127.0.0.1:9121", "reason": None}}
        raise webapp_launcher.GatewayUnreachable("auth-status timeout")

    monkeypatch.setattr(webapp_launcher, "_control", _serving_without_auth)
    serving = webapp_access._gateway_state(tmp_path)
    assert serving["state"] == "serving"
    assert serving["auth_verified"] is False
    assert webapp_access.serves_config(
        {"enabled": True, "mode": "lan", "port": 9121, "gateway": serving},
        expected_auth_mode="basic",
    ) is False


def test_sign_out_all_fails_closed_when_live_gateway_unreachable_or_refuses(monkeypatch, tmp_path):
    from hermes_cli import webapp_access, webapp_launcher

    monkeypatch.setattr(webapp_access, "gateway_home", lambda: tmp_path)

    def _unreachable(_home, _verb, params=None):
        raise webapp_launcher.GatewayUnreachable("control timeout")

    monkeypatch.setattr(webapp_launcher, "_control", _unreachable)
    monkeypatch.setattr(webapp_launcher, "_gateway_state", lambda _home: "ready")
    with pytest.raises(webapp_access.WebappAccessError, match="Could not sign out"):
        webapp_access.sign_out_all()

    monkeypatch.setattr(
        webapp_launcher,
        "_control",
        lambda _home, _verb, params=None: {"ok": False, "error": "draining"},
    )
    with pytest.raises(webapp_access.WebappAccessError, match="draining"):
        webapp_access.sign_out_all()


def test_inline_password_under_deferred_restart_invokes_live_sign_out(client, restarts, no_nous, monkeypatch):
    from hermes_cli import webapp_access

    sign_outs: list[bool] = []

    def _sign_out():
        sign_outs.append(True)
        return {"signed_out": True, "serving": True, "sign_in_gate": True, "connections_closed": 1}

    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(webapp_access, "sign_out_all", _sign_out)

    resp = client.post(
        "/api/webapp-access/start",
        json={
            "mode": "lan",
            "auth_mode": "basic",
            "username": "operator",
            "password": "rotated-inline-password",
        },
    )
    assert resp.status_code == 200, resp.text
    assert sign_outs == [True]
    assert resp.json()["revoked"]["connections_closed"] == 1


def test_password_set_and_reset_refuse_inherited_env_and_clear_home_dotenv_shadows(
    client, restarts, no_nous, monkeypatch
):
    from hermes_cli.config import get_env_path

    # Inherited env override must block both set and reset (#14).
    monkeypatch.setenv("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "env-pinned-old")
    set_refused = client.post(
        "/api/webapp-access/password",
        json={"username": "admin", "password": "new-password-123"},
    )
    assert set_refused.status_code == 400, set_refused.text
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" in set_refused.json()["detail"]

    reset_refused = client.post("/api/webapp-access/reset", json={"skip_restart": True})
    assert reset_refused.status_code == 400, reset_refused.text
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" in reset_refused.json()["detail"]

    # Clearing inherited env and placing the override only in home .env allows clean removal.
    monkeypatch.delenv("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", raising=False)
    env_path = get_env_path()
    env_path.write_text("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=dotenv-old\n", encoding="utf-8")

    set_ok = client.post(
        "/api/webapp-access/password",
        json={"username": "admin", "password": "new-password-123"},
    )
    assert set_ok.status_code == 200, set_ok.text
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" not in env_path.read_text(encoding="utf-8")

    # Reset also clears HERMES_DASHBOARD_BASIC_AUTH_PASSWORD / _SECRET from home .env.
    env_path.write_text(
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=dotenv-old\nHERMES_DASHBOARD_BASIC_AUTH_SECRET=old-secret-1234567890\n",
        encoding="utf-8",
    )
    reset_ok = client.post("/api/webapp-access/reset", json={"skip_restart": True})
    assert reset_ok.status_code == 200, reset_ok.text
    after_env = env_path.read_text(encoding="utf-8")
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" not in after_env
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET" not in after_env
    assert reset_ok.json()["basic_auth_configured"] is False


def test_reset_refuses_checkout_dotenv_and_windows_case_variant_signing_secret(
    client, restarts, no_nous, tmp_path, monkeypatch
):
    """[CN-fork] P-204 (#14): checkout .env and Windows case-variant HERMES_DASHBOARD_BASIC_AUTH_SECRET refuse reset."""
    from hermes_cli import _startup_fast, dashboard_password

    fake_checkout = tmp_path / "checkout"
    fake_checkout.mkdir()
    checkout_env = fake_checkout / ".env"
    checkout_env.write_text(
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET=checkout-pinned-signing-secret-123456\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(_startup_fast, "project_root_str", lambda: str(fake_checkout))

    # First configure a normal basic password and enable webapp so config.yaml has enabled=True.
    set_ok = client.post(
        "/api/webapp-access/password",
        json={"username": "admin", "password": "valid-password-123"},
    )
    assert set_ok.status_code == 200, set_ok.text
    from hermes_cli import webapp_access as wa_mod
    wa_mod.serve("0.0.0.0", "", port=9121)
    assert wa_mod.access_status()["enabled"] is True

    # Reset must refuse when checkout .env supplies HERMES_DASHBOARD_BASIC_AUTH_SECRET
    # WITHOUT mutating webapp.enabled to False (P2-3).
    reset_refused = client.post("/api/webapp-access/reset", json={"skip_restart": True})
    assert reset_refused.status_code == 400, reset_refused.text
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET" in reset_refused.json()["detail"]
    assert wa_mod.access_status()["enabled"] is True

    # Windows case-variant check must also cover HERMES_DASHBOARD_BASIC_AUTH_SECRET.
    lower_env = tmp_path / "lower.env"
    lower_env.write_text("hermes_dashboard_basic_auth_secret=lower-pinned-secret\n", encoding="utf-8")
    case_reason = dashboard_password._case_variant_refusal(
        [lower_env],
        is_windows=True,
        names=dashboard_password.SHADOWING_ENV + ("HERMES_DASHBOARD_BASIC_AUTH_SECRET",),
    )
    assert case_reason is not None
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET" in case_reason


def test_serves_config_rejects_mismatched_live_bind_host_or_public_url_and_normalizes_default_port():
    from hermes_cli.webapp_access import serves_config

    # Switching LAN -> public on the same port while old 0.0.0.0 listener is still serving must NOT verify.
    stale_lan_for_public = {
        "enabled": True,
        "mode": "public",
        "port": 9121,
        "public_url": "https://hermes.example.com/hermes",
        "gateway": {
            "state": "serving",
            "url": "http://127.0.0.1:9121",
            "bind_host": "0.0.0.0",
            "public_url": "",
            "auth_required": True,
            "auth_providers": ["basic"],
            "auth_verified": True,
        },
    }
    assert serves_config(stale_lan_for_public, expected_auth_mode="basic") is False

    # Matching loopback bind + matching public_url + default HTTP port 80 must verify.
    live_public_default_port = {
        "enabled": True,
        "mode": "public",
        "port": 80,
        "public_url": "https://hermes.example.com/hermes",
        "gateway": {
            "state": "serving",
            "url": "http://127.0.0.1",
            "bind_host": "127.0.0.1",
            "public_url": "https://hermes.example.com/hermes",
            "auth_required": True,
            "auth_providers": ["basic"],
            "auth_verified": True,
        },
    }
    assert serves_config(live_public_default_port, expected_auth_mode="basic") is True


def test_m3_managed_tickets_probe_advertises_webapp_basic_auth_v1(monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime_tickets as grt

    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    grt.cmd_gateway_tickets(SimpleNamespace(probe=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload["managed_lifecycle_revision"] >= 1
    assert "webapp_basic_auth_v1" in payload["managed_capabilities"]
