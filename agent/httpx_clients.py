"""Shared httpx client helpers for agent/provider runtimes.

Windows can spend hundreds of milliseconds in ``SSLContext.load_verify_locations``
for each new httpx/OpenAI/Anthropic client.  A gateway process creates several
clients while constructing every AIAgent, so reusing a process-wide SSL context
keeps session startup from paying that certificate-load cost repeatedly.
"""
from __future__ import annotations


import asyncio
import os
import ssl
import threading
from functools import lru_cache
from typing import Iterable

import certifi

from agent.network_proxy import current_policy, managed_launch


_CA_FILE_ENV_VARS = (
    "HERMES_CA_BUNDLE",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)


def _env_file(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value and os.path.isfile(value):
            return value
    return ""


def _env_dir(name: str) -> str:
    value = os.getenv(name, "").strip()
    return value if value and os.path.isdir(value) else ""


@lru_cache(maxsize=8)
def _shared_ssl_context(cafile: str, capath: str) -> ssl.SSLContext:
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    if capath:
        return ssl.create_default_context(capath=capath)
    return ssl.create_default_context(cafile=certifi.where())


def get_shared_ssl_context() -> ssl.SSLContext:
    """Return a cached SSL context matching httpx's CA lookup policy.

    httpx normally builds a fresh context per client.  Passing this context into
    client constructors preserves certificate verification while amortizing the
    expensive CA-bundle load across the process.
    """

    cafile = _env_file(*_CA_FILE_ENV_VARS)
    capath = "" if cafile else _env_dir("SSL_CERT_DIR")
    return _shared_ssl_context(cafile, capath)


def proxy_for_base_url(base_url: str | None) -> str | None:
    from agent.process_bootstrap import _get_proxy_for_base_url

    return _get_proxy_for_base_url(base_url)


def keepalive_socket_options() -> list[tuple]:
    """TCP keepalive socket options for long-lived provider connections.

    Without these, a half-open connection (provider crash / silent network
    drop / LB idle-kill with no FIN) leaves a blocking ``recv`` waiting
    indefinitely — the kernel never learns the peer is gone.  Enabling
    keepalive makes the kernel probe after 30s idle, every 10s, giving up
    after 3 misses (~60s), at which point the socket errors out and the
    streaming reader unblocks so the agent's retry loop can reconnect.

    Falls back to bare ``SO_KEEPALIVE`` on platforms without the per-socket
    tuning knobs (e.g. macOS lacks ``TCP_KEEPIDLE``).
    """

    import socket as _socket

    opts: list[tuple] = [(_socket.SOL_SOCKET, _socket.SO_KEEPALIVE, 1)]
    if hasattr(_socket, "TCP_KEEPIDLE"):
        opts.append((_socket.IPPROTO_TCP, _socket.TCP_KEEPIDLE, 30))
        opts.append((_socket.IPPROTO_TCP, _socket.TCP_KEEPINTVL, 10))
        opts.append((_socket.IPPROTO_TCP, _socket.TCP_KEEPCNT, 3))
    elif hasattr(_socket, "TCP_KEEPALIVE"):
        opts.append((_socket.IPPROTO_TCP, _socket.TCP_KEEPALIVE, 30))
    return opts


def build_httpx_client(
    *,
    base_url: str | None = None,
    timeout=None,
    headers=None,
    socket_options: Iterable[tuple] | None = None,
    verify=None,
    client_cls=None,
    async_mode: bool = False,
):
    """Build a sync or async httpx client using the shared SSL context.

    ``socket_options`` is used by the primary chat client to keep TCP
    keepalives.  Supplying a custom transport disables httpx's env-proxy
    discovery, so in that path we explicitly forward the matching proxy URL.

    ``verify`` honors a caller-supplied verification policy (``False``, a CA
    bundle path, or an ``ssl.SSLContext`` from config-level ``ssl_verify`` /
    ``ca_bundle`` settings).  ``None``/``True`` — the "default verification"
    cases — use the cached shared context so the expensive CA-bundle load
    stays amortized across the process.
    """

    import httpx

    if verify is None or verify is True:
        verify = get_shared_ssl_context()
    kwargs = {"verify": verify}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if headers is not None:
        kwargs["headers"] = headers
    kwargs["trust_env"] = False
    # An unbound client needs per-request selection only if there is a
    # routing decision to make. Leave the default HTTPX transport replaceable
    # for ordinary clients, including direct local probes.
    policy = current_policy() if not base_url or managed_launch() else None
    if policy and (policy.managed or policy.http or policy.https or policy.invalid):
        kwargs["transport"] = routed_transport(httpx, policy, model=True, async_mode=async_mode,
                                               verify=verify, socket_options=socket_options)
    elif socket_options is not None:
        transport_cls = httpx.AsyncHTTPTransport if async_mode else httpx.HTTPTransport
        kwargs["transport"] = transport_cls(
            verify=verify, socket_options=socket_options, proxy=proxy_for_base_url(base_url),
        )
    elif base_url:
        kwargs["proxy"] = proxy_for_base_url(base_url)
    factory = client_cls or (httpx.AsyncClient if async_mode else httpx.Client)
    return factory(**kwargs)


def build_openai_http_client():
    """Build an OpenAI SDK default client with cached certificate state."""

    import httpx
    from openai import DefaultHttpxClient

    transport = routed_transport(httpx, current_policy(), model=True, async_mode=False,
                                 verify=get_shared_ssl_context())
    return DefaultHttpxClient(transport=transport, trust_env=False)


def build_openai_async_http_client():
    """Build an OpenAI SDK async default client with cached certificate state."""

    import httpx
    from openai import DefaultAsyncHttpxClient

    transport = routed_transport(httpx, current_policy(), model=True, async_mode=True,
                                 verify=get_shared_ssl_context())
    return DefaultAsyncHttpxClient(transport=transport, trust_env=False)


def routed_transport(httpx_mod, policy=None, *, async_mode=False, model=False, validate=None,
                     direct=None, **options):
    """Choose again on each hop, even when no SDK base URL was supplied.

    Own the transports for this client alone. The optional direct transport can
    carry a connect-time DNS guard; validate also checks URLs before proxy use.
    """
    if policy is None:
        policy = current_policy()
    factory = httpx_mod.AsyncHTTPTransport if async_mode else httpx_mod.HTTPTransport
    transports = {None: direct if direct is not None else factory(**options)}
    lock = threading.Lock()

    def select(request):
        # A bad ambient proxy or a missing optional SOCKS transport must never
        # prevent a direct local request. Build only the selected pool.
        address = policy.proxy_for(str(request.url), model=model)
        with lock:
            if address not in transports:
                transports[address] = factory(proxy=address, **options)
            return transports[address]

    if async_mode:
        class AsyncRouter(httpx_mod.AsyncBaseTransport):
            async def handle_async_request(self, request):
                if validate:
                    await asyncio.to_thread(validate, str(request.url))
                return await select(request).handle_async_request(request)

            async def aclose(self):
                for transport in transports.values():
                    await transport.aclose()

        return AsyncRouter()

    class Router(httpx_mod.BaseTransport):
        def handle_request(self, request):
            if validate:
                validate(str(request.url))
            return select(request).handle_request(request)

        def close(self):
            for transport in transports.values():
                transport.close()

    return Router()
