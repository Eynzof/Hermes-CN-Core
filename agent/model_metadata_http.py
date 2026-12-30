"""Model probes share chat's TLS policy, with scoped redirect credentials, and can be switched off.

Inside :func:`offline` every resolver step marked :func:`offline_skip` is skipped rather than failed: no
request, so no failure cooldown, negative memo or warning is recorded. A reader with no turn to pay for a
probe (an idle session's status-bar meter) gets the resolver's answer from what is already known locally.
"""
from __future__ import annotations

import contextvars
import functools
import os
from contextlib import ExitStack, contextmanager
from typing import Optional

# None outside offline(); inside it, the config dict the resolution reads (None = the ambient profile's).
_OFFLINE: contextvars.ContextVar[Optional[tuple]] = contextvars.ContextVar("model_metadata_offline", default=None)


@contextmanager
def offline(config: Optional[dict] = None):
    """Resolve without the network, credentials or cache writes for the duration of the block (this
    context only), reading *config* (a session's own, e.g. a frozen worker's) for its config-only steps."""
    token = _OFFLINE.set((config,))
    try:
        yield
    finally:
        _OFFLINE.reset(token)


def is_offline() -> bool:
    return _OFFLINE.get() is not None


def offline_config() -> Optional[dict]:
    """The config an :func:`offline` block bound, else None (read the ambient profile's)."""
    bound = _OFFLINE.get()
    return bound[0] if bound is not None else None


def offline_skip(answer=None):
    """Mark a resolver step that reaches the network: inside :func:`offline` it answers
    ``answer(*args, **kwargs)`` (None when no *answer*) instead of running."""
    def mark(step):
        @functools.wraps(step)
        def gated(*args, **kwargs):
            if _OFFLINE.get() is not None:
                return answer(*args, **kwargs) if answer is not None else None
            return step(*args, **kwargs)
        return gated
    return mark

# Wall-clock cap on one probe (headers + whole body), on top of the per-op httpx timeouts.
TOTAL_DEADLINE_S = 15.0


def resolve_verify(base_url: str = ""):
    from agent.ssl_verify import platform_ssl_context, resolve_httpx_verify

    settings = {}
    if base_url:
        try:
            from hermes_cli.config import get_custom_provider_tls_settings

            settings = get_custom_provider_tls_settings(base_url)
        except Exception:
            pass  # Metadata remains optional when config discovery fails.
    verify = resolve_httpx_verify(
        ca_bundle=settings.get("ssl_ca_cert"),
        ssl_verify=settings.get("ssl_verify"),
        base_url=base_url,
    )
    # trust_env=False disables HTTPX's CA lookup. Honor an operator bundle in
    # addition to OS trust, while preserving per-provider overrides.
    if verify is not False and not settings.get("ssl_ca_cert") and os.environ.get("SSL_CERT_FILE"):
        return platform_ssl_context()
    return verify


def routing(url: str) -> dict:
    from agent.httpx_clients import proxy_for_base_url

    return {"proxy": proxy_for_base_url(url), "trust_env": False}


@contextmanager
def stream(url: str, *, headers=None, params=None, timeout=10.0, verify=None):
    import httpx
    from agent.deadline import DeadlineExpired, run_bounded_sync
    from hermes_cli.urllib_security import url_origin

    origin = url_origin(url)
    private_headers = {name.lower() for name in headers or {} if name.lower() not in {"accept", "user-agent"}}
    private_headers.update({"authorization", "cookie", "proxy-authorization"})

    def scope_credentials(request):
        if url_origin(str(request.url)) != origin:
            for name in private_headers:
                request.headers.pop(name, None)

    if isinstance(timeout, tuple):
        connect, read = timeout
        timeout = httpx.Timeout(read, connect=connect)
    from agent.network_proxy import current_policy

    verify = resolve_verify() if verify is None else verify
    policy = current_policy()
    with ExitStack() as stack:
        # Let HTTPX own the transport. Its native proxy option is per-client,
        # so reuse a client per route and reselect on cross-route redirects.
        clients = {}

        def client_for(target):
            proxy = policy.proxy_for(str(target), model=True)
            if proxy not in clients:
                clients[proxy] = stack.enter_context(httpx.Client(
                    verify=verify, trust_env=False, proxy=proxy, timeout=timeout,
                    event_hooks={"request": [scope_credentials]},
                ))
            return clients[proxy]

        # The caller owns client setup. A constructor failure must surface
        # before dispatching the bounded network operation.
        initial = client_for(url)

        def fetch():
            client = initial
            request = client.build_request("GET", url, headers=headers, params=params)
            history = []
            while True:
                response = client.send(request, stream=True, follow_redirects=False)
                response.history = history
                if response.next_request is None:
                    if response.is_success:  # rejections close without waiting for the body
                        response.read()
                    return response
                response.close()
                if len(history) >= client.max_redirects:
                    raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)
                history = [*history, response]
                request = response.next_request
                client = client_for(request.url)

        # Probes run inside requests (session.create resolves the context window through them), and
        # httpx timeouts bound each socket op, not the exchange: a body trickling in under the read
        # timeout, or a hung DNS lookup, would hold the caller for as long as it lasts. Leaving the
        # client block on expiry closes the pool under the abandoned worker.
        bounded = run_bounded_sync(fetch, TOTAL_DEADLINE_S, label=f"model metadata {origin}")
        if bounded.timed_out:
            raise DeadlineExpired(f"model metadata {origin}", TOTAL_DEADLINE_S)
        try:
            yield bounded.value
        finally:
            bounded.value.close()

def get(url: str, *, headers=None, params=None, timeout=10.0, verify=None):
    with stream(url, headers=headers, params=params, timeout=timeout, verify=verify) as response:
        return response
