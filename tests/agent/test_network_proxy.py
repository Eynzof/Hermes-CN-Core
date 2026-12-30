"""P-225. Exercise real local clients with a refusing proxy and no external DNS."""
import json
import os
import urllib.request

import pytest

from tests.agent.network_proxy_fixtures import isolate, listener


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    isolate(monkeypatch)


@pytest.mark.parametrize("mode", ["manual", "system"])
def test_local_model_paths(monkeypatch, tmp_path, mode):
    from agent.httpx_clients import build_httpx_client
    from agent.process_bootstrap import build_keepalive_http_client
    from hermes_cli.local_runtime import detect, endpoint, supervisor
    from hermes_cli.models_local import ollama_model_supports_thinking, probe_ollama_local_models
    from hermes_cli.web_routers.local_models import _router_request

    with listener(407) as (bad_port, leaked), listener() as (port, calls):
        proxy = f"http://127.0.0.1:{bad_port}"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "HERMES_MANAGED_PROXY_URL"):
            monkeypatch.setenv(key, proxy)
        monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", mode)
        base = f"http://127.0.0.1:{port}"
        auth = {"Authorization": "Bearer synthetic-local"}
        assert detect.probe_port(port).router_mode
        model = supervisor.LlamaServerSupervisor(tmp_path / "unused", tmp_path, port=port)
        model._wait_health(2)
        assert "test" in model.models()
        assert endpoint.managed_get_json(base, "synthetic-local", "/props", 2)["build_info"]
        assert _router_request({"base_url": base + "/v1", "api_key": "synthetic-local"},
                               "/models", timeout=2)["data"]
        assert probe_ollama_local_models(base, headers=auth) == ["test"]
        assert ollama_model_supports_thinking("test", base, "synthetic-local")
        for client in (build_keepalive_http_client(base), build_httpx_client(base_url=base)):
            with client:
                assert client.get(base + "/v1/models", headers=auth).status_code == 200
        assert any(header == auth["Authorization"] for _, header in calls)
        assert not leaked


@pytest.mark.parametrize("host", ["localhost.", "one.localhost", "127.23.4.1", "[::1]",
                                  "[::ffff:127.0.0.2]", "192.168.5.2", "10.1.3.4", "172.20.5.5",
                                  "[fd00::20]", "office.local", "ollama", "work.lab.test"])
def test_forced_model_routes(monkeypatch, host):
    from agent.process_bootstrap import _get_proxy_for_base_url

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("OLLAMA_HOST", "http://work.lab.test:1222")
    assert _get_proxy_for_base_url(f"http://{host}:1222/v1") is None
    assert _get_proxy_for_base_url("https://notlocalhost.example:1222/v1")


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
def test_proxy_mode_and_worker(monkeypatch, scheme):
    from agent.network_proxy import current_policy
    from agent.web_search_provider import web_worker_env

    proxy = scheme + "://127.0.0.1:1234"
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", proxy)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_BYPASS", ".office.example,::1")
    monkeypatch.setenv("HTTPS_PROXY", "http://inherited.invalid:5")
    policy = current_policy()
    assert policy.proxy_for("https://web.example") == proxy
    assert policy.proxy_for("https://sub.office.example") is None
    child = web_worker_env(dict(os.environ, DDGS_PROXY="stale", primp_proxy="stale"))
    assert not {"DDGS_PROXY", "primp_proxy", "HERMES_MANAGED_PROXY_URL"}.intersection(child)
    assert child["https_proxy"] == child["HTTPS_PROXY"] == child["http_proxy"] == child["HTTP_PROXY"] == proxy
    assert "office.example" in child["no_proxy"] == child["NO_PROXY"]
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "direct")
    assert current_policy().proxy_for("https://web.example") is None
    child = web_worker_env(dict(os.environ))
    assert "HTTPS_PROXY" not in child and child["NO_PROXY"] == child["no_proxy"] == "*"
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "system")
    assert current_policy().proxy_for("https://web.example") == "http://inherited.invalid:5"


def test_only_no_proxy_preserves_system_discovery(monkeypatch):
    from agent.network_proxy import current_policy

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "system")
    monkeypatch.setenv("no_proxy", ".example.test")
    monkeypatch.setattr(urllib.request, "getproxies_macosx_sysconf",
                        lambda: {"https": "http://os.invalid:123"}, raising=False)
    assert current_policy().proxy_for("https://external.invalid") == "http://os.invalid:123"
    assert current_policy().proxy_for("https://www.example.test") is None
    monkeypatch.setenv("NO_PROXY", "*")
    assert current_policy().proxy_for("https://external.invalid") is None


def test_actual_dotenv_and_admin(monkeypatch, tmp_path):
    from agent.network_proxy import current_policy
    from hermes_cli import env_loader, managed_scope

    for key in ("_LOADED_DOTENV_KEYS", "_MANAGED_DOTENV_KEYS", "_DOTENV_PUBLISHED"):
        monkeypatch.setattr(env_loader, key, type(getattr(env_loader, key))())
    admin = tmp_path / "managed"
    admin.mkdir()
    monkeypatch.setattr(managed_scope, "get_managed_dir", lambda: admin)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "direct")
    content = "https_proxy=http://user.invalid:7\nDDGS_PROXY=http://user.invalid:8\nHERMES_MANAGED_PROXY_MODE=manual\n"
    (tmp_path / ".env").write_text(content, encoding="utf-8")
    (admin / ".env").write_text("HTTPS_PROXY=http://admin.invalid:9\n", encoding="utf-8")
    for name in ("https_proxy", "DDGS_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "")
    env_loader.load_hermes_dotenv(hermes_home=tmp_path, load_external_secrets=False)
    policy = current_policy()
    assert policy.mode == "direct"
    assert policy.proxy_for("https://remote.example") == "http://admin.invalid:9"
    assert policy.proxy_for("https://box.local") is None
    status = policy.status()
    assert {"key": "HTTPS_PROXY", "source": "admin"} in status["conflicts"]
    assert {"key": "DDGS_PROXY", "source": "dotenv"} in status["conflicts"]
    assert "invalid" not in json.dumps(status)
    assert (tmp_path / ".env").read_text(encoding="utf-8") == content


def test_ambient_wildcard_disables_manual_without_mutating_env(monkeypatch):
    from agent.network_proxy import current_policy

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "internal.example")
    monkeypatch.setenv("no_proxy", "*")
    policy = current_policy()
    assert policy.proxy_for("https://api.example") is None
    assert policy.worker_env({})["NO_PROXY"] == "*"
    assert policy.status()["effectiveScheme"] is None
    assert policy.status()["conflicts"] == [{"key": "NO_PROXY", "source": "environment"}]
    assert os.environ["NO_PROXY"] == "internal.example"


@pytest.mark.parametrize("name", ["http_proxy", "HTTPS_PROXY", "all_proxy", "NO_PROXY", "ddgs_proxy",
                                  "PRIMP_PROXY", "WS_PROXY", "wss_proxy", "SOCKS_PROXY"])
def test_conflict_names_only(monkeypatch, name):
    from agent.network_proxy import current_policy
    from hermes_cli import env_loader

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "direct")
    monkeypatch.setattr(env_loader, "proxy_env_sources", lambda: {name: "dotenv"})
    monkeypatch.setenv(name, "http://sensitive.invalid:8")
    policy = current_policy()
    status = policy.status()
    assert status["conflicts"] == [{"key": name, "source": "dotenv"}]
    assert "sensitive" not in json.dumps(status) + repr(policy)


def test_anthropic_and_openai_use_real_local_model(monkeypatch):
    from agent.anthropic_adapter import build_anthropic_client
    from agent.process_bootstrap import build_keepalive_http_client
    from openai import OpenAI

    with listener(407) as (port, leaked), listener() as (dest, calls):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{port}")
        base = f"http://127.0.0.1:{dest}"
        with OpenAI(base_url=base + "/v1", api_key="test", max_retries=0,
                    http_client=build_keepalive_http_client()) as client:
            assert client.models.list().data[0].id == "test"
        with build_anthropic_client("test", base_url=base) as client:
            assert client.models.list().data[0].id == "test"
        assert len(calls) == 2 and not leaked


@pytest.mark.parametrize("mode", ["manual", "direct", None])
def test_anthropic_bearer_refresh_and_local_bypass(monkeypatch, mode):
    from agent.anthropic_adapter import build_anthropic_client

    with listener(407) as (port, leaked), listener() as (dest, calls):
        proxy = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("HTTP_PROXY", proxy)
        if mode:
            monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", mode)
            monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", proxy)
        tokens = iter(["first", "second"])
        with build_anthropic_client(lambda: next(tokens), base_url=f"http://127.0.0.1:{dest}") as client:
            for _ in range(2):
                assert client.models.list().data[0].id == "test"
        assert [auth for _, auth in calls] == ["Bearer first", "Bearer second"]
        assert client.is_closed() and not leaked


def test_anthropic_bearer_uses_managed_proxy(monkeypatch):
    import httpx
    from agent.anthropic_adapter import build_anthropic_client

    with listener(407) as (port, requests):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{port}")
        with build_anthropic_client(lambda: "temporary", base_url="https://foundry.invalid") as client:
            assert not client._client.follow_redirects
            with pytest.raises(httpx.ProxyError):
                client._client.get("https://foundry.invalid/v1/models")
        assert requests == [("foundry.invalid:443", None)]
        assert client.is_closed()


def test_untrusted_snapshot_rejected_even_with_environment_proxy(monkeypatch):
    from agent.network_proxy import current_policy, ProxyConfigurationError

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_VERSION", "19")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    for authority in ("user:sensitive@", "sensitive%40", "sensitive#", "sensitive?", "sensitive/"):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://{authority}host:8888")
        policy = current_policy()
        assert policy.proxy_for("http://localhost") is None
        with pytest.raises(ProxyConfigurationError):
            policy.proxy_for("http://example.test")
        assert "sensitive" not in repr(policy) + json.dumps(policy.status())


def test_no_launch_proxy_credentials_in_routed_profile(monkeypatch):
    from agent import secret_scope
    from agent.network_proxy import current_policy
    from hermes_cli import env_loader

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "system")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:sensitive@launch.invalid:80")
    monkeypatch.setattr(env_loader, "proxy_env_sources", lambda: {"HTTPS_PROXY": "dotenv"})
    monkeypatch.setattr(secret_scope, "serves_routed_profile", lambda: True)
    monkeypatch.setattr(secret_scope, "current_secret_scope", dict)
    monkeypatch.setattr("agent.network_proxy._os_proxies", dict)
    policy = current_policy()
    assert policy.proxy_for("https://remote.example") is None
    assert "HTTPS_PROXY" not in policy.worker_env(dict(os.environ))


def test_worker_respects_routed_profile_and_bypass(monkeypatch):
    from agent import secret_scope
    from agent.network_proxy import current_policy
    from hermes_cli import env_loader

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "system")
    monkeypatch.setenv("DDGS_PROXY", "http://launch.invalid:9")
    monkeypatch.setattr(env_loader, "proxy_env_sources", lambda: {"DDGS_PROXY": "dotenv"})
    monkeypatch.setattr(secret_scope, "serves_routed_profile", lambda: True)
    monkeypatch.setattr(secret_scope, "current_secret_scope", lambda: {"NO_PROXY": ".office.test"})
    monkeypatch.setattr("agent.network_proxy._os_proxies", dict)
    env = current_policy().worker_env(dict(os.environ))
    assert "DDGS_PROXY" not in env
    assert ".office.test" in env["no_proxy"] == env["NO_PROXY"]


def test_managed_client_rechecks_model_host_on_each_request(monkeypatch):
    from agent.httpx_clients import build_httpx_client
    from agent.process_bootstrap import build_keepalive_http_client

    with listener(407) as (bad_port, leaked), listener() as (port, calls):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://127.0.0.1:{bad_port}")
        for build in (build_keepalive_http_client, build_httpx_client):
            with build(base_url="https://public.example/v1") as client:
                url = f"http://127.0.0.1:{port}/models"
                assert client.get(url, headers={"Authorization": "Bearer synthetic-local"}).status_code == 200
        assert len(calls) == 2 and not leaked


def test_empty_model_base_defers_invalid_snapshot_until_remote_request(monkeypatch):
    from agent.network_proxy import ProxyConfigurationError
    from agent.process_bootstrap import build_keepalive_http_client

    with listener() as (dest, hits), listener(407) as (proxy, leaked):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"http://user:invalid@127.0.0.1:{proxy}")
        with build_keepalive_http_client("") as client:
            assert client.get(f"http://127.0.0.1:{dest}/models", timeout=3).status_code == 200
            with pytest.raises(ProxyConfigurationError):
                client.get("https://remote.example/models", timeout=3)
        assert hits == [("/models", None)]
        assert not leaked


def test_worker_ipv6_exceptions_are_httpx_compatible(monkeypatch):
    import httpx
    from agent.web_search_provider import web_worker_env

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_BYPASS", "[::1], 192.168.1.5")
    child = web_worker_env({})
    for key, value in child.items():
        monkeypatch.setenv(key, value)
    with httpx.Client():
        assert child["NO_PROXY"] == child["no_proxy"]
        entries = child["no_proxy"].split(",")
        assert entries.count("::1") == 1 and "[::1]" not in entries
        assert "192.168.1.5" in entries


def test_managed_ollama_capability_uses_supplied_httpx_transport(monkeypatch):
    import httpx
    from hermes_cli.models_local import ollama_model_supports_thinking

    requests = []

    def capture(request):
        requests.append(request)
        return httpx.Response(200, json={"capabilities": ["thinking"]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(capture)))
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://127.0.0.1:9")
    assert ollama_model_supports_thinking("test", "http://localhost:11434/v1", lambda: "minted")
    assert requests[0].headers["Authorization"] == "Bearer minted"


@pytest.mark.parametrize("probe", ["metadata", "client", "unbound"])
def test_unmanaged_client_accepts_an_injected_transport(monkeypatch, probe):
    import httpx
    from agent import model_metadata_http
    from agent.httpx_clients import build_httpx_client

    original = httpx.Client
    seen = []

    def reply(request):
        seen.append((request.url.host, request.headers["Authorization"]))
        return httpx.Response(200, json={"data": []})

    def client_with_transport(**options):
        return original(**options, transport=httpx.MockTransport(reply))

    monkeypatch.setattr(httpx, "Client", client_with_transport)
    url = "http://127.0.0.1:8000/v1/models"
    headers = {"Authorization": "Bearer local"}
    if probe == "metadata":
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        assert model_metadata_http.get(url, headers=headers).status_code == 200
    else:
        with build_httpx_client(base_url=url if probe == "client" else None) as client:
            assert client.get(url, headers=headers).status_code == 200
    assert seen == [("127.0.0.1", "Bearer local")]


@pytest.mark.parametrize("managed", [False, True])
def test_metadata_redirect_reselects_direct_route_and_strips_auth(monkeypatch, managed):
    from agent import model_metadata_http

    with listener() as (port, local):
        target = f"http://127.0.0.1:{port}/models"
        with listener(302, redirect_to=target) as (proxy, proxied):
            address = f"http://127.0.0.1:{proxy}"
            if managed:
                monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
                monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", address)
            else:
                monkeypatch.setenv("HTTP_PROXY", address)
            url = "http://provider.example/models"
            response = model_metadata_http.get(url, headers={"Authorization": "Bearer test"})
            assert response.status_code == 200
            assert [r.status_code for r in response.history] == [302]
            assert proxied == [(url, "Bearer test")]
            assert local == [("/models", None)]


@pytest.mark.parametrize("host", ["0.0.0.0", "[::]", "[::ffff:0.0.0.0]", "box.localhost", "localhost."])
def test_direct_routing_does_not_grant_loopback_trust(monkeypatch, host):
    from agent.network_proxy import current_policy
    from agent.proxy_bypass import is_loopback_host, loopback_connect_kwargs

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")
    monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", "http://127.0.0.1:9")
    assert not is_loopback_host(host)
    assert current_policy().proxy_for(f"http://{host}:8080/v1", model=True) is None
    assert loopback_connect_kwargs(f"ws://{host}:8080/") == {"proxy": None}
