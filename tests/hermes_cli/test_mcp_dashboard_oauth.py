"""Dashboard HTTP contract for hosted MCP OAuth."""

import asyncio
from unittest.mock import patch

import pytest
import hermes_cli.web_server_mcp as _web_server_mcp
import hermes_cli.web_server_profiles as _web_server_profiles


def _client():
    from starlette.testclient import TestClient

    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


@pytest.fixture(autouse=True)
def _clear_flows():
    from hermes_cli import web_server

    _web_server_mcp._mcp_oauth_flows.clear()
    web_server.app.state.auth_required = False
    yield
    _web_server_mcp._mcp_oauth_flows.clear()
    web_server.app.state.auth_required = False


def test_hosted_auth_start_returns_public_authorization_url(monkeypatch):
    from hermes_cli import web_server

    client = _client()
    client.post(
        "/api/mcp/servers",
        json={"name": "reports", "url": "https://mcp.example/mcp", "auth": "oauth"},
    )

    def fake_worker(flow, cfg):
        import asyncio

        asyncio.run(flow.publish_authorization_url("https://idp.example/authorize?state=s1"))

    monkeypatch.setattr(_web_server_mcp, "_run_dashboard_mcp_oauth", fake_worker)
    with patch(
        "hermes_cli.dashboard_auth.prefix.resolve_public_url",
        return_value="https://agent.example",
    ):
        response = client.post("/api/mcp/servers/reports/auth")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "authorization_required"
    assert body["authorization_url"] == "https://idp.example/authorize?state=s1"
    flow = _web_server_mcp._mcp_oauth_flows[body["flow_id"]]
    assert flow.redirect_uri == "https://agent.example/api/mcp/oauth/callback/reports"


def test_hosted_callback_bypasses_gated_cookie_auth(monkeypatch):
    import asyncio

    from starlette.testclient import TestClient

    from hermes_cli import web_server
    from tools.mcp.dashboard_oauth import DashboardOAuthFlow

    flow = DashboardOAuthFlow(
        flow_id="flow-gated",
        server_name="reports",
        hermes_home="/tmp/hermes-test",
        redirect_uri="https://agent.example/api/mcp/oauth/callback/reports",
    )
    asyncio.run(
        flow.publish_authorization_url(
            "https://idp.example/authorize?state=expected"
        )
    )
    _web_server_mcp._mcp_oauth_flows[flow.flow_id] = flow
    monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)

    response = TestClient(web_server.app).get(
        "/api/mcp/oauth/callback/reports?code=abc&state=expected"
    )

    assert response.status_code == 200
    assert flow._callback == ("abc", "expected", None)


def test_hosted_auth_allows_same_server_name_in_different_profiles(tmp_path, monkeypatch):
    from hermes_cli import web_server
    from tools.mcp.dashboard_oauth import DashboardOAuthFlow

    profile_home = tmp_path / "profiles" / "work"
    profile_home.mkdir(parents=True)
    monkeypatch.setattr(_web_server_profiles, "_resolve_profile_dir", lambda _name: profile_home)

    existing = DashboardOAuthFlow(
        flow_id="existing-default",
        server_name="reports",
        hermes_home=str(tmp_path / "default"),
        redirect_uri="https://agent.example/callback/existing",
    )
    _web_server_mcp._mcp_oauth_flows[existing.flow_id] = existing

    def fake_worker(flow, cfg):
        import asyncio

        asyncio.run(flow.publish_authorization_url("https://idp.example/authorize?state=work"))

    with patch("hermes_cli.mcp_config._get_mcp_servers", return_value={"reports": {"url": "https://mcp.example"}}), \
         patch.object(_web_server_mcp, "_run_dashboard_mcp_oauth", fake_worker):
        response = _client().post("/api/mcp/servers/reports/auth?profile=work")

    assert response.status_code != 409




def test_flow_status_does_not_expose_authorization_code():
    from hermes_cli import web_server
    from tools.mcp.dashboard_oauth import DashboardOAuthFlow

    flow = DashboardOAuthFlow(
        flow_id="flow-status",
        server_name="reports",
        hermes_home="/tmp/hermes-test",
        redirect_uri="https://agent.example/api/mcp/oauth/callback/flow-status",
    )
    flow.authorization_url = "https://idp.example/authorize"
    flow.status = "approved"
    flow._callback = ("secret-code", "secret-state")
    _web_server_mcp._mcp_oauth_flows[flow.flow_id] = flow

    response = _client().get("/api/mcp/oauth/flows/flow-status")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert "secret-code" not in response.text
    assert "secret-state" not in response.text


def test_cancel_marks_the_flow_terminal_for_a_retrying_worker():
    """DELETE /flows/{id} is a user cancellation: the worker's next attempt must not re-mint the
    flow behind the dashboard's back (it would reopen a URL the user just dismissed)."""
    from tools.mcp.dashboard_oauth import DashboardOAuthFlow

    flow = DashboardOAuthFlow(
        flow_id="flow-cancel-retry",
        server_name="reports",
        hermes_home="/tmp/hermes-test",
        redirect_uri="https://agent.example/api/mcp/oauth/callback/reports",
    )
    asyncio.run(flow.publish_authorization_url("https://idp.example/authorize?state=first"))
    _web_server_mcp._mcp_oauth_flows[flow.flow_id] = flow
    flow.mark_worker_done()  # [CN-fork] 12833c5f8a: cancel waits for the worker; none runs in this test

    assert _client().delete("/api/mcp/oauth/flows/flow-cancel-retry").json()["ok"] is True
    with pytest.raises(RuntimeError, match="cancelled"):
        asyncio.run(flow.publish_authorization_url("https://idp.example/authorize?state=second"))
    assert flow.snapshot()["status"] == "error"


def test_logout_removes_only_selected_profile_tokens(tmp_path, monkeypatch):
    # [CN-fork] 253efacc0d：DELETE /api/mcp/servers/{name}/auth?profile=… 只清所选 profile 的令牌
    # 并禁用该 server（Desktop REST）；v0.23.6 上移植在 hermes_cli/web_routers/mcp.py。
    from hermes_cli.config import load_config, save_config
    from hermes_constants import get_hermes_home
    from mcp.shared.auth import OAuthToken
    from tools.mcp.oauth import HermesTokenStorage

    current_home = get_hermes_home()
    work_home = tmp_path / "work"
    work_home.mkdir()
    monkeypatch.setattr(_web_server_profiles, "_resolve_profile_dir", lambda _name: work_home)
    current = HermesTokenStorage("reports", hermes_home=current_home)
    work = HermesTokenStorage("reports", hermes_home=work_home)
    for storage in (current, work):
        asyncio.run(storage.set_tokens(OAuthToken(access_token="test-access", token_type="Bearer")))
    with _web_server_profiles._profile_scope("work"):
        save_config({"mcp_servers": {"reports": {"url": "https://mcp.example/mcp", "auth": "oauth", "enabled": True}}})

    response = _client().delete("/api/mcp/servers/reports/auth?profile=work")

    assert response.status_code == 200
    assert asyncio.run(work.get_tokens()) is None
    assert asyncio.run(current.get_tokens()) is not None
    with _web_server_profiles._profile_scope("work"):
        assert load_config()["mcp_servers"]["reports"]["enabled"] is False


def test_cancel_acknowledges_only_after_worker_releases_server():
    # [CN-fork] 12833c5f8a：取消授权要等 worker 释放 server 后才返回（Desktop 不再 409）；
    # 官方 cancel_mcp_oauth_flow 立即返回，v0.23.6 上移植在 web_routers/mcp.py 的 _wait_for_flow_worker。
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from tools.mcp.dashboard_oauth import DashboardOAuthFlow

    flow = DashboardOAuthFlow(
        flow_id="cancel-cleanup", server_name="reports",
        hermes_home="/tmp/hermes-test", redirect_uri="https://agent.example/callback",
    )
    _web_server_mcp._mcp_oauth_flows[flow.flow_id] = flow
    cancelled = threading.Event()
    mark_error = flow.mark_error

    def begin_cancel(error, *args, **kwargs):
        mark_error(error, *args, **kwargs)
        cancelled.set()

    with patch.object(flow, "mark_error", side_effect=begin_cancel), ThreadPoolExecutor() as pool:
        response = pool.submit(_client().delete, f"/api/mcp/oauth/flows/{flow.flow_id}")
        try:
            assert cancelled.wait(5)
            assert not response.done(), "Cancellation must retain the busy state during worker cleanup"
        finally:
            flow.mark_worker_done()
        assert response.result(timeout=5).status_code == 200
        assert flow.worker_done
