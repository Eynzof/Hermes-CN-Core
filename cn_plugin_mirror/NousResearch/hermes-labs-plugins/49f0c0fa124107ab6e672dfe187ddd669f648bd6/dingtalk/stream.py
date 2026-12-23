"""[CN-fork] P-139: one DingTalk Stream connection, replacing dingtalk-stream 0.24.3's own ``start()`` loop.

The SDK loop hides everything the gateway has to report: it never says when the socket opens or why the
handshake was refused, sleeps 10 seconds after each failed handshake, logs the connection ticket, and
retries forever. Here one call is one connection: ``on_open`` fires once messages can arrive, a clean
server-side close returns, and every failure raises. Frame handling and ACKs stay in the SDK
(``client.background_task``). The adapter owns retries and the published status.
"""

import asyncio
import importlib.util
import json
import logging
import platform
import threading
from typing import Any, Callable, Optional
from urllib.parse import quote_plus
from urllib.request import getproxies

logger = logging.getLogger(__name__)

HANDSHAKE_TIMEOUT = (10, 20)  # seconds: connect, read


class StreamRejected(Exception):
    """DingTalk answered the handshake with a refusal; ``credentials`` marks a wrong Client ID / Secret."""

    def __init__(self, message: str, *, credentials: bool = False):
        super().__init__(message)
        self.credentials = credentials


def request_ticket(client: Any) -> dict:
    """POST the Stream handshake and return ``{"endpoint", "ticket"}`` (blocking; raises on any failure)."""
    import requests

    subscriptions = [{"type": "CALLBACK", "topic": topic} for topic in client.callback_handler_map]
    if getattr(client, "_is_event_required", False):
        subscriptions.insert(0, {"type": "EVENT", "topic": "*"})
    response = requests.post(
        client.OPEN_CONNECTION_API, timeout=HANDSHAKE_TIMEOUT,
        headers={"Accept": "application/json", "User-Agent": f"DingTalkStream/1.0 Hermes Python/{platform.python_version()}"},
        json={"clientId": client.credential.client_id, "clientSecret": client.credential.client_secret,
              "subscriptions": subscriptions, "ua": "dingtalk-sdk-python/hermes"})
    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    if response.status_code >= 300 or not (data.get("endpoint") and data.get("ticket")):
        detail = " ".join(str(data[key]) for key in ("code", "message") if data.get(key))[:200]
        raise StreamRejected(f"DingTalk refused the Stream connection: HTTP {response.status_code} {detail}".rstrip(),
                             credentials=response.status_code == 401)
    return data


async def _off_loop(func: Callable[[], Any]) -> Any:
    """Await blocking *func* on a daemon thread, so a stalled proxy or DNS lookup neither freezes the gateway
    loop (NousResearch/hermes-agent#144992) nor holds up shutdown as an executor thread would."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(result: Any, error: Optional[BaseException]) -> None:
        if future.done():
            return
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)

    def work() -> None:
        result, error = None, None
        try:
            result = func()
        except Exception as exc:
            error = exc
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            logger.debug("DingTalk handshake finished after the event loop closed")

    threading.Thread(target=work, name="dingtalk-open-connection", daemon=True).start()
    return await future


def _proxy_lookup() -> Callable[[Any], Optional[str]]:
    """``websockets``' own proxy choice, wherever this version keeps it (``uri`` in 15, ``proxy`` from 16)."""
    try:
        from websockets.proxy import get_proxy
    except ImportError:
        from websockets.uri import get_proxy
    return get_proxy


def websocket_proxy_options(uri: str) -> dict:
    """``websockets.connect`` options for a system SOCKS proxy this runtime cannot use.

    websockets prefers the SOCKS entry of the system proxies (macOS proxy apps set it next to the HTTP one)
    and then fails without ``python-socks``, which the frozen runtime does not carry. Use the HTTP proxy
    set beside it, or connect directly when there is none.
    """
    if importlib.util.find_spec("python_socks") is not None:
        return {}
    from websockets.uri import parse_uri

    chosen = _proxy_lookup()(parse_uri(uri))
    if not chosen or not chosen.startswith("socks"):
        return {}
    fallback = getproxies().get("https") or ""
    return {"proxy": fallback if fallback.startswith(("http://", "https://")) else None}


async def run_connection(client: Any, on_open: Callable[[], None]) -> None:
    """Open one Stream connection and dispatch its frames until it closes."""
    import websockets

    client.pre_start()
    ticket = await _off_loop(lambda: request_ticket(client))
    uri = f'{ticket["endpoint"]}?ticket={quote_plus(ticket["ticket"])}'
    frames: set[asyncio.Task] = set()
    async with websockets.connect(uri, **websocket_proxy_options(uri)) as websocket:
        client.websocket = websocket
        on_open()
        async for raw in websocket:
            task = asyncio.create_task(client.background_task(json.loads(raw)))
            frames.add(task)
            task.add_done_callback(frames.discard)
