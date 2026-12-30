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
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test proxy")])
    now = datetime.now(UTC)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.SubjectAlternativeName([
                       x509.IPAddress(ip_address("127.0.0.1")), x509.DNSName("provider.example"),
                   ]), critical=False)
                   .sign(key, hashes.SHA256()))
    cert, pem = tmp_path / "test.pem", tmp_path / "test.key"
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    return context


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
@pytest.mark.asyncio
async def test_httpx_mcp_and_requests(monkeypatch, tmp_path, scheme):
    from agent.process_bootstrap import build_keepalive_http_client
    from agent.web_search_provider import web_request
    from tools.mcp_tool import _ensure_mcp_sdk, sdk_httpx
    from tools.mcp_tool_transport import _mcp_proxy_mounts

    tls = _tls(tmp_path, monkeypatch) if scheme == "https" else None
    if tls:
        # The proxy TLS leg has its own certifi-backed context.
        monkeypatch.setattr("certifi.where", lambda: str(tmp_path / "test.pem"))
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
            mounts = _mcp_proxy_mounts(module, url, True, None)
            async with module.AsyncClient(mounts=mounts, trust_env=False) as client:
                assert (await client.get(url, timeout=3)).status_code == 200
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
