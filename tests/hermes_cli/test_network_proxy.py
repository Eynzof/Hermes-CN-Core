"""Only authenticated, fixed-target, credential-free, bounded network probes."""

import httpx
import pytest
from starlette.testclient import TestClient

from tests.agent.network_proxy_fixtures import isolate, listener

ROOT = "/api/network-proxy"


@pytest.fixture
def client(monkeypatch):
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    isolate(monkeypatch)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_VERSION", "17")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "socks5h://example.invalid:12")
    api = TestClient(app)
    api.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    yield api
    api.close()


def test_gate_and_rejected_input(client):
    api = TestClient(client.app)
    assert api.get(ROOT + "/status").status_code in (401, 403)
    assert api.post(ROOT + "/probe", json={"target": "xai"}).status_code in (401, 403)
    for bad in ({"url": "sensitive"}, {"target": "https://sensitive/"},
                {"target": "duckduckgo", "extra": "sensitive"}, {"target": []}):
        response = client.post(ROOT + "/probe", json=bad)
        assert response.status_code in (400, 422)
        assert "sensitive" not in response.text


def test_status_and_blocked_secret(client, monkeypatch):
    response = client.get(ROOT + "/status")
    assert response.status_code == 200 and "example.invalid" not in response.text
    result = response.json()
    assert result["managedVersion"] == "17" and result["mode"] == "manual"
    assert result["loopbackEnforced"] and result["effectiveScheme"] == "socks5h"
    assert result["stackCapabilities"]["aiohttp"] == []
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://test:sensitive@127.0.0.1:9")
    response = client.get(ROOT + "/status")
    assert "sensitive" not in response.text and "127.0" not in response.text
    assert response.json()["conflicts"] == [{"key": "HERMES_MANAGED_PROXY_URL", "source": "security"}]
    blocked = client.post(ROOT + "/probe", json={"target": "duckduckgo"}).json()
    assert blocked["status"] == "conflict_blocked" and blocked["route"] == "none"


def test_real_connect_without_credentials(client, monkeypatch):
    with listener(407) as (port, requests):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{port}")
        result = client.post(ROOT + "/probe", json={"target": "xai"}).json()
        assert result["status"] == "proxy_auth_required"
        assert result["elapsedMs"] >= 0 and result["route"] == "proxy"
        assert requests == [("api.x.ai:443", None)]


@pytest.mark.parametrize(("code", "status"), [(200, "ok"), (403, "target_responded_auth_or_limit"),
                                             (429, "target_responded_auth_or_limit"), (302, "ok")])
def test_fixed_target_does_not_follow(client, monkeypatch, code, status):
    calls = []

    async def fake(self, request):
        calls.append(str(request.url))
        assert not {"authorization", "cookie", "proxy-authorization"}.intersection(request.headers)
        assert request.extensions["timeout"]["connect"] == 3
        return httpx.Response(code, headers={"Location": "https://blocked.invalid"}, content=b"sensitive")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake)
    response = client.post(ROOT + "/probe", json={"target": "duckduckgo"})
    assert "sensitive" not in response.text
    result = response.json()
    assert result["status"] == status and result["httpStatus"] == code
    assert calls == ["https://duckduckgo.com/"]
    monkeypatch.setenv("HERMES_MANAGED_PROXY_BYPASS", "duckduckgo.com")
    assert client.post(ROOT + "/probe", json={"target": "duckduckgo"}).json()["status"] == "bypassed_direct"


def test_existing_frozen_cli_runs_packaged_ddgs_worker(monkeypatch):
    import argparse
    import io
    import sys
    from pathlib import Path
    from hermes_cli.main import _register_internal_worker_subcommands
    from plugins.web.ddgs import provider

    parser = argparse.ArgumentParser()
    _register_internal_worker_subcommands(parser.add_subparsers())
    worker = Path(provider.__file__).resolve().with_name("_search_worker.py")
    args = parser.parse_args(["__run-script", str(worker)])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", [sys.executable])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"test_hook":"empty"}'))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setenv("HERMES_DDGS_ALLOW_TEST_HOOKS", "1")
    with pytest.raises(SystemExit) as completed:
        args.func(args)
    assert completed.value.code == 0
    assert '"ok": true' in sys.stdout.getvalue()


@pytest.mark.parametrize(("exc", "status"), [
    (httpx.ConnectTimeout("private"), "timeout"),
    (httpx.ConnectError("private"), "proxy_unreachable"),
    (httpx.ConnectError("CERTIFICATE_VERIFY_FAILED private"), "tls_error"),
    (httpx.RemoteProtocolError("private"), "protocol_mismatch"),
])
def test_safe_failure_stages(client, monkeypatch, exc, status):
    async def fail(self, request):
        raise exc

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    response = client.post(ROOT + "/probe", json={"target": "xai"})
    assert response.json()["status"] == status
    assert "private" not in response.text and "example.invalid" not in response.text


@pytest.mark.parametrize(("scheme", "first_byte", "expected"), [
    ("socks5h", b"\x05", "protocol_mismatch"),
    ("https", b"\x16", "tls_error"),
])
def test_probe_rejects_plaintext_handshake(client, monkeypatch, scheme, first_byte, expected):
    with listener(reject_handshake=True) as (port, hits):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"{scheme}://127.0.0.1:{port}")
        response = client.post(ROOT + "/probe", json={"target": "duckduckgo"})
        assert hits == [first_byte]
    assert response.status_code == 200
    assert response.json()["route"] == "proxy"
    assert response.json()["status"] == expected
    assert "127.0.0.1" not in response.text and "Bad Request" not in response.text


def test_malformed_system_proxy_never_echoed(client, monkeypatch):
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "system")
    monkeypatch.setenv("HTTPS_PROXY", "http://:badport")
    response = client.post(ROOT + "/probe", json={"target": "xai"})
    assert response.status_code == 200
    assert response.json()["status"] == "protocol_mismatch"
    assert "badport" not in response.text


def test_probe_unknown_failure_is_redacted(client, monkeypatch, caplog):
    async def fail(self, request):
        raise RuntimeError("sensitive-diagnostic")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    response = client.post(ROOT + "/probe", json={"target": "xai"})
    assert response.status_code == 200
    assert response.json()["status"] == "proxy_unreachable"
    assert "sensitive-diagnostic" not in response.text + caplog.text


def test_probe_tls_in_context_with_cycle():
    import ssl
    from hermes_cli.web_routers.network_proxy import _failure

    outer = httpx.ConnectError("wrapper")
    outer.__cause__ = OSError("other cause")
    outer.__context__ = ssl.SSLError("handshake")
    outer.__cause__.__context__ = outer
    assert _failure(outer) == "tls_error"
    outer.__context__ = None
    assert _failure(outer) == "proxy_unreachable"
