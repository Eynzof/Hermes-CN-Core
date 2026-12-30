"""Network paths in the managed runtime, tested with local servers or stub transports."""
import socket

import httpx
import pytest
import requests

from tests.agent.network_proxy_fixtures import isolate, listener


@pytest.fixture(autouse=True)
def manual(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "socks5h://127.0.0.1:9")


def test_provider_paths_all_reach_proxy(monkeypatch):
    from plugins.web import _common, keyless_mcp
    from plugins.web.brave_free.provider import BraveFreeWebSearchProvider
    from plugins.web.exa.provider import ExaWebSearchProvider
    from plugins.web.firecrawl import provider as fire
    from plugins.web.tavily import provider as tavily
    from plugins.web.xai.provider import XAIWebSearchProvider
    from plugins.web.xai import x_search as x_search_tool

    def env(key):
        return "test" if key.endswith("API_KEY") else ""

    monkeypatch.setattr("agent.web_search_provider.get_provider_env", env)
    monkeypatch.setattr(fire, "_env", env)
    monkeypatch.setattr("tools.tool_backend_helpers.read_web_capability_selection", lambda cap: "firecrawl")
    monkeypatch.setattr(_common, "use_keyless", lambda *a: False)
    monkeypatch.setattr(x_search_tool, "_get_x_search_int", lambda *a: 0 if a[0] == "retries" else 2)
    with listener(407) as (port, hits):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{port}")
        assert not BraveFreeWebSearchProvider().search("offline")["success"]
        with pytest.raises(httpx.ProxyError):
            tavily._tavily_request("extract", {"urls": ["https://example.invalid"]}, api_key="test")
        _, error = XAIWebSearchProvider._post_responses("https://api.x.ai/v1", {}, "test", 2, is_oauth_path=False)
        assert error
        assert not ExaWebSearchProvider().search("q")["success"]
        assert not fire.FirecrawlWebSearchProvider().search("q")["success"]
        with pytest.raises(keyless_mcp.KeylessMCPError):
            keyless_mcp.mcp_call("https://mcp.exa.ai/mcp", "search", {})
        with pytest.raises(requests.ConnectionError):
            x_search_tool._post_with_retries("https://api.x.ai/v1/responses", {}, {})
        assert hits == [(host + ":443", None) for host in (
            "api.search.brave.com", "api.tavily.com", "api.x.ai", "api.exa.ai",
            "api.firecrawl.dev", "mcp.exa.ai", "api.x.ai",
        )]


def test_ddgs_worker_receives_only_scoped_env(monkeypatch):
    from plugins.web.ddgs import provider

    seen = {}
    class Stop(Exception):
        pass

    def capture(env):
        seen.update(env)
        raise Stop

    monkeypatch.setattr(provider, "_spawn_worker", capture)
    monkeypatch.setenv("DDGS_PROXY", "http://stale.invalid")
    monkeypatch.setenv("PRIMP_PROXY", "http://stale.invalid")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_BYPASS", ".example.test")
    with pytest.raises(Stop):
        provider._run_ddgs_search_bounded("offline", 1)
    assert seen["HTTPS_PROXY"] == seen["https_proxy"] == "socks5h://127.0.0.1:9"
    assert ".example.test" in seen["NO_PROXY"]
    assert not {"PRIMP_PROXY", "DDGS_PROXY", "HERMES_MANAGED_PROXY_URL"}.intersection(seen)


def test_frozen_worker_argv_has_no_user_script(monkeypatch):
    from plugins.web.ddgs import provider

    class Stop(Exception):
        pass

    def capture(args, **kwargs):
        from pathlib import Path

        worker = Path(provider.__file__).resolve().with_name("_search_worker.py")
        assert args == [provider.sys.executable, "__run-script", str(worker)]
        raise Stop

    monkeypatch.setattr(provider.sys, "frozen", True, raising=False)
    monkeypatch.setattr(provider.subprocess, "Popen", capture)
    with pytest.raises(Stop):
        provider._spawn_worker({})


def test_unsafe_redirect_blocked_before_proxy(monkeypatch):
    from utils import url_safety as safety

    calls = []

    def reply(self, request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/metadata"})

    def resolve(host, port=None):
        ip = "93.184.216.34" if host == "example.test" else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    monkeypatch.setattr(safety, "_getaddrinfo", resolve)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    with safety.create_ssrf_safe_client(follow_redirects=True) as client:
        with pytest.raises(safety.SSRFConnectionBlocked):
            client.get("https://example.test/")
    assert calls == ["example.test"]


@pytest.mark.asyncio
async def test_mcp_mount_dials_only_configured_proxy(monkeypatch):
    from tools.mcp.connection import _ensure_mcp_sdk, sdk_httpx
    from tools.mcp.transport import _mcp_proxy_mounts

    if not _ensure_mcp_sdk():
        pytest.skip("optional MCP SDK unavailable")
    module = sdk_httpx()
    url = "https://mcp.example.test/"
    with listener(407) as (port, hits):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{port}")
        mounts = _mcp_proxy_mounts(module, url, True, None)
        assert mounts
        async with module.AsyncClient(mounts=mounts, trust_env=False) as client:
            with pytest.raises(module.ProxyError):
                await client.get(url)
        assert hits == [("mcp.example.test:443", None)]
        monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "direct")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
        from utils.url_safety import SSRFConnectionBlocked

        with listener() as (dest, calls):
            local_url = f"http://127.0.0.1:{dest}/mcp"
            mounts = _mcp_proxy_mounts(module, local_url, True, None)
            async with module.AsyncClient(mounts=mounts, trust_env=False) as client:
                assert (await client.get(local_url)).status_code == 200
                with pytest.raises(SSRFConnectionBlocked):
                    await client.get("http://169.254.169.254/metadata")
            assert calls == [("/mcp", None)]
        assert len(hits) == 1


def test_managed_rest_shape_and_auth(monkeypatch):
    from plugins.web.exa import provider as exa
    from plugins.web.firecrawl import provider as fire

    calls = []

    def exa_request(session, method, url, **kwargs):
        assert session.trust_env is False
        assert kwargs["allow_redirects"] is False
        calls.append((url, kwargs["headers"]["x-api-key"]))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"results":[{"url":"https://page.invalid","title":"a","highlights":["b"],"text":"c"}]}'
        return response

    def fire_request(url, **kwargs):
        calls.append((url, kwargs["headers"]["Authorization"]))
        assert kwargs["trust_env"] is False
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data":{"web":[{"url":"u"}]}})

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "direct")
    monkeypatch.setattr(exa, "provider_env", lambda k: "synthetic")
    monkeypatch.setattr(exa, "use_keyless", lambda *a: False)
    monkeypatch.setattr(requests.Session, "request", exa_request)
    monkeypatch.setattr(fire.httpx, "post", fire_request)
    monkeypatch.setattr(fire, "_env", lambda k: "synthetic" if k.endswith("API_KEY") else "")
    monkeypatch.setattr("tools.tool_backend_helpers.read_web_capability_selection", lambda cap: "firecrawl")
    provider = exa.ExaWebSearchProvider()
    assert provider.search("query")["data"]["web"][0]["description"] == "b"
    assert provider.extract(["https://page.invalid"])[0]["content"] == "c"
    assert fire.FirecrawlWebSearchProvider().search("query")["data"]["web"][0]["url"] == "u"
    assert calls == [("https://api.exa.ai/search", "synthetic"),
                     ("https://api.exa.ai/contents", "synthetic"),
                     ("https://api.firecrawl.dev/v2/search", "Bearer synthetic")]
