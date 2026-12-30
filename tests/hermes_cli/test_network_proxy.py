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


@pytest.mark.parametrize("mode", ["direct", "manual"])
def test_frozen_ddgs_worker_keeps_sanitized_parent_environment(monkeypatch, tmp_path, mode):
    import os
    import subprocess
    import sys

    from agent.web_search_provider import web_worker_env
    from plugins.web.ddgs import provider
    from terminal_backends.local import _sanitize_subprocess_env

    isolate(monkeypatch)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", mode)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_BYPASS", "bypass.test,[::1]")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if mode == "manual":
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "socks5h://127.0.0.1:1080")
    (tmp_path / ".env").write_text(
        "NO_PROXY=[::1],internal.corp\nDDGS_PROXY=http://ddgs:9999\n"
        "HTTPS_PROXY=http://u:SECRET@corp:8080\nOPENAI_API_KEY=sk-test-leak\n",
        encoding="utf-8",
    )
    expected = web_worker_env(_sanitize_subprocess_env(dict(os.environ)))
    assert expected["HERMES_HOME"] == str(tmp_path)
    assert not {"OPENAI_API_KEY", "DDGS_PROXY"}.intersection(expected)
    if mode == "direct":
        assert expected["NO_PROXY"] == "*" and "HTTPS_PROXY" not in expected
    else:
        assert expected["HTTPS_PROXY"] == "socks5h://127.0.0.1:1080"
        assert "bypass.test" in expected["NO_PROXY"] and "127.0.0.1" in expected["NO_PROXY"]

    # Only replace the bootloader and the network call. Check the environment at
    # DDGS.text inside the real worker, returning changed names and never values.
    bootstrap = """
import os, runpy, sys, types
from contextlib import nullcontext
sys.frozen = True
before = dict(os.environ)
def text(*args, **kwargs):
    keys = before.keys() | os.environ.keys()
    watched = [k for k in keys if k.upper().endswith('_PROXY') or
               k.startswith('HERMES_MANAGED_PROXY_') or k == 'OPENAI_API_KEY']
    changed = sorted(k for k in watched if before.get(k) != os.environ.get(k))
    return [{'title': 'offline', 'body': ','.join(changed)}]
ddgs = sys.modules['ddgs'] = types.ModuleType('ddgs')
ddgs.DDGS = lambda **kwargs: nullcontext(types.SimpleNamespace(text=text))
runpy.run_module('hermes_cli._frozen_main', run_name='__main__')
"""
    popen = subprocess.Popen

    def frozen_popen(argv, **kwargs):
        sent = kwargs["env"]
        changed = {k for k in expected.keys() | sent.keys() if expected.get(k) != sent.get(k)}
        assert changed <= {"PYTHONPATH"}  # _spawn_worker adds the live package directory
        return popen([argv[0], "-c", bootstrap, *argv[1:]], **kwargs)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(subprocess, "Popen", frozen_popen)
    hits = provider._run_ddgs_search_bounded("offline", 1)
    assert hits[0]["description"] == ""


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
