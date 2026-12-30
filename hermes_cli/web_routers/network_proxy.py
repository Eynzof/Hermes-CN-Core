"""Authenticated, read-only routing diagnostics. Never return an exception or echo input."""
from __future__ import annotations

import asyncio
import json
import ssl
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
import httpx

from agent.httpx_clients import get_shared_ssl_context
from agent.network_proxy import current_policy

router = APIRouter(prefix="/api/network-proxy")
_TARGETS = {"duckduckgo": "https://duckduckgo.com/", "xai": "https://api.x.ai/"}


@router.get("/status")
def network_proxy_status():
    return current_policy().status()


async def _target(request: Request) -> str:
    # FastAPI's automatic validation errors echo the offending input. Keep the
    # failure body constant, including for malformed JSON and extra URL fields.
    rejected = HTTPException(400, "Invalid probe target")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 256:
            raise rejected
        raw.extend(chunk)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise rejected from None
    if request.query_params or not isinstance(data, dict) or set(data) != {"target"}:
        raise rejected
    target = data["target"]
    if not isinstance(target, str) or target not in _TARGETS:
        raise rejected
    return target


def _failure(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, httpx.ProxyError) and "407" in str(exc):
        return "proxy_auth_required"
    cause = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(cause):
            return "tls_error"
        cause = cause.__cause__
    if isinstance(exc, (httpx.ProxyError, httpx.ProtocolError, httpx.UnsupportedProtocol)):
        return "protocol_mismatch"
    return "proxy_unreachable"


async def _probe(url: str, proxy: str | None) -> int:
    # The outer deadline includes DNS, proxy and TLS. Never buffer a response body.
    async with httpx.AsyncClient(proxy=proxy, trust_env=False, verify=get_shared_ssl_context(),
                                 timeout=httpx.Timeout(8, connect=3), follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            return response.status_code


def _response_status(code: int, bypassed: bool) -> str:
    if code == 407:
        return "proxy_auth_required"
    if bypassed:
        return "bypassed_direct"
    if code in (401, 403, 429):
        return "target_responded_auth_or_limit"
    return "ok"


@router.post("/probe")
async def network_proxy_probe(request: Request):
    target = await _target(request)
    url = _TARGETS[target]
    policy = current_policy()
    result = {"target": target, "status": "conflict_blocked", "route": "none", "elapsedMs": 0}
    if policy.conflicts:
        return result
    start = time.monotonic()
    try:
        proxy = policy.proxy_for(url)
        if proxy and urlsplit(proxy).username is not None:
            return result  # never replay credentials from a system proxy
        result["route"] = "proxy" if proxy else "direct"
        code = await asyncio.wait_for(_probe(url, proxy), timeout=8)
        result["httpStatus"] = code
        result["status"] = _response_status(code, not proxy and bool(policy.https))
    except (httpx.HTTPError, OSError, ValueError, ImportError) as exc:
        result["status"] = _failure(exc)
    result["elapsedMs"] = int((time.monotonic() - start) * 1000)
    return result
