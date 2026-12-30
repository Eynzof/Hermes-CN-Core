"""Real HTTP, TLS-to-proxy and SOCKS handshakes. Every socket terminates locally."""
import os
import ssl
import socket
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

import pytest

from tests.agent.network_proxy_fixtures import isolate, listener


@pytest.fixture(autouse=True)
def manual(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "manual")


def _tls(tmp_path, monkeypatch):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    from truststore._ssl_constants import _original_SSLContext

    # A separate CA and leaf work with the macOS system verifier as well as
    # HTTPX's OpenSSL and primp's TLS stack. Never alter the host trust store.
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local test CA")])
    now = datetime.now(UTC)
    builder = (x509.CertificateBuilder().issuer_name(ca_name)
               .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1)))
    ca = (builder.subject_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number())
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test proxy")])
    certificate = (builder.subject_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number())
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
                   .add_extension(x509.SubjectAlternativeName([
                       x509.IPAddress(ip_address("127.0.0.1")), x509.DNSName("provider.example"),
                   ]), critical=False)
                   .sign(ca_key, hashes.SHA256()))
    bundle, cert, pem = tmp_path / "ca.pem", tmp_path / "test.pem", tmp_path / "test.key"
    bundle.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    # The model client can install the platform TLS verifier process-wide.
    context = _original_SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    return context


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
@pytest.mark.asyncio
async def test_httpx_mcp_and_requests(monkeypatch, tmp_path, scheme):
    from agent.process_bootstrap import build_keepalive_http_client
    from agent.web_search_provider import web_request
    from tools.mcp.connection import _ensure_mcp_sdk, sdk_httpx
    from tools.mcp.transport import _build_mcp_http_client

    tls = _tls(tmp_path, monkeypatch) if scheme == "https" else None
    if tls:
        # The proxy TLS leg has its own certifi-backed context.
        monkeypatch.setattr("certifi.where", lambda: str(tmp_path / "ca.pem"))
    socks = scheme.startswith("socks")
    url = "http://origin.invalid/models"
    with listener(socks=socks, tls=tls) as (port, hits):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"{scheme}://127.0.0.1:{port}")
        with build_keepalive_http_client(url) as client:
            assert client.get(url, timeout=3).status_code == 200
        if socks:
            assert hits[0] == ("SOCKS", b"origin.invalid")
        if _ensure_mcp_sdk():
            module = sdk_httpx()
            async with _build_mcp_http_client(
                module, url, headers=None, timeout=module.Timeout(3), ssl_verify=True, client_cert=None,
            ) as client:
                assert (await client.get(url)).status_code == 200
        if scheme == "socks5":
            # Requests resolves socks5 locally. No system DNS is used.
            original = socket.getaddrinfo
            monkeypatch.setattr("socket.getaddrinfo", lambda host, *a, **kw:
                                original("127.0.0.1" if host == "origin.invalid" else host, *a, **kw))
        response = web_request("get", url, timeout=3, verify=os.getenv("SSL_CERT_FILE") or True)
        assert response.status_code == 200
        assert hits[-1][0] == ("/models" if socks else url)


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
def test_primp_auto_proxy(monkeypatch, tmp_path, scheme):
    primp = pytest.importorskip("primp")
    from agent.web_search_provider import web_worker_env

    tls = _tls(tmp_path, monkeypatch) if scheme == "https" else None
    with listener(socks=scheme.startswith("socks"), tls=tls) as (port, hits), listener(403) as (dest, direct):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"{scheme}://127.0.0.1:{port}")
        env = web_worker_env({})
        for name, value in env.items():
            if name.lower() != "no_proxy":
                monkeypatch.setenv(name, value)
        # Standalone library check, no DNS. Remove loopback exemptions ONLY
        # here to distinguish the mock origin from the proxy for each scheme.
        url = f"http://127.0.0.1:{dest}/"
        client = primp.Client(timeout=3, ca_cert_file=os.getenv("SSL_CERT_FILE"))
        assert client.get(url).status_code == 200
        assert hits and not direct
        monkeypatch.setenv("NO_PROXY", env["NO_PROXY"])
        monkeypatch.setenv("no_proxy", env["no_proxy"])
        assert primp.Client(timeout=3).get(url).status_code == 403
        assert direct


@pytest.mark.parametrize("host", ["127.0.0.1", "provider.example"])
def test_direct_web_client_uses_ssl_cert_file(monkeypatch, tmp_path, host):
    import httpx
    from agent.web_search_provider import web_httpx_options

    monkeypatch.setenv("HERMES_MANAGED_PROXY_MODE", "direct")
    monkeypatch.delenv("HERMES_CA_BUNDLE", raising=False)
    tls = _tls(tmp_path, monkeypatch)
    resolve = socket.getaddrinfo

    def local_dns(name, *args, **kwargs):
        return resolve("127.0.0.1" if name == "provider.example" else name, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_dns)
    with listener(tls=tls) as (port, hits), listener(407) as (proxy, leaked):
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy}")
        url = f"https://{host}:{port}/search"
        options = web_httpx_options(url)
        assert options["trust_env"] is False
        assert httpx.get(url, timeout=3, **options).status_code == 200
        assert options["verify"].verify_mode == ssl.CERT_REQUIRED
        assert hits == [("/search", None)]
        assert not leaked


@pytest.mark.parametrize("managed", [False, True])
def test_model_metadata_ssl_cert_file_and_local_bypass(monkeypatch, tmp_path, managed):
    from agent import model_metadata_http

    if not managed:
        monkeypatch.delenv("HERMES_MANAGED_PROXY_MODE")
    tls = _tls(tmp_path, monkeypatch)
    with listener(tls=tls) as (port, hits), listener(407) as (proxy, leaked):
        for key in ("HTTPS_PROXY", "HERMES_MANAGED_PROXY_URL"):
            monkeypatch.setenv(key, f"http://127.0.0.1:{proxy}")
        url = f"https://127.0.0.1:{port}/v1/models"
        assert model_metadata_http.get(url, timeout=3).status_code == 200
        assert hits == [("/v1/models", None)] and not leaked


def _provider_probe(method, base, monkeypatch):
    from starlette.testclient import TestClient
    from hermes_cli.web_routers import config_env
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from tui_gateway.server import handle_request

    if method.startswith("provider."):
        reply = handle_request({"jsonrpc": "2.0", "id": 1, "method": method,
                                "params": {"provider": "custom", "base_url": base}})
        return reply["result"]
    if method == "validate":
        monkeypatch.setitem(config_env._CREDENTIAL_PROBES, "OPENAI_API_KEY", (base + "/models", "bearer"))
        body = {"key": "OPENAI_API_KEY", "value": "test-only"}
    else:
        body = {"name": "Demo", "model": "test", "base_url": base}
    client = TestClient(app, headers={_SESSION_HEADER_NAME: _SESSION_TOKEN})
    try:
        return client.post("/api/providers/" + method, json=body).json()
    finally:
        client.close()


_PROBES = ("provider.probe", "provider.models", "custom-endpoints/validate", "validate")


@pytest.mark.parametrize("scheme", ["http", "https", "socks5"])
@pytest.mark.parametrize("method", _PROBES)
def test_managed_provider_probe_external(monkeypatch, tmp_path, scheme, method):
    tls = _tls(tmp_path, monkeypatch) if scheme == "https" else None
    if tls:
        monkeypatch.setattr("certifi.where", lambda: str(tmp_path / "ca.pem"))
    socks = scheme == "socks5"
    with listener(socks=socks, tls=tls) as (port, hits):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"{scheme}://127.0.0.1:{port}")
        result = _provider_probe(method, "http://origin.invalid/v1", monkeypatch)
        assert result["ok"], (result, hits)
        paths = ["/v1/models"]
        if method == "custom-endpoints/validate":
            paths.append("/v1/chat/completions")
        if socks:
            assert hits[::2] == [("SOCKS", b"origin.invalid")] * len(paths)
            assert [path for path, _ in hits[1::2]] == paths
        else:
            assert [url for url, _ in hits] == ["http://origin.invalid" + path for path in paths]


@pytest.mark.parametrize("scheme", ["http", "https", "socks5"])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_managed_provider_probe_loopback(monkeypatch, host, scheme):
    if host == "localhost":
        # Keep the URL intact while selecting the same address family as our listener.
        resolve = socket.getaddrinfo
        monkeypatch.setattr(socket, "getaddrinfo", lambda name, *a, **kw:
                            resolve("127.0.0.1" if name in ("localhost", b"localhost") else name, *a, **kw))
    with listener(reject_handshake=True) as (proxy, leaked), listener(ipv6=host == "[::1]") as (port, direct):
        monkeypatch.setenv("HERMES_MANAGED_PROXY_URL", f"{scheme}://127.0.0.1:{proxy}")
        for method in _PROBES:
            result = _provider_probe(method, f"http://{host}:{port}/v1", monkeypatch)
            assert result["ok"], (method, result)
        assert [path for path, _ in direct] == ["/v1/models"] * 3 + ["/v1/chat/completions", "/v1/models"]
        assert not leaked
