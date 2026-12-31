"""Profile-bound Volcengine headers and proxy-aware, non-redirecting WebSockets."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from urllib.parse import unquote, urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from agent.httpx_clients import get_shared_ssl_context
from agent.network_proxy import current_policy
from speech.voice.doubao.protocol import MAX_FRAME, SpeechError
from speech.voice.live_policy import MissingLiveCredential

APP_ID = "VOLCENGINE_VOICE_APP_ID"
ACCESS_TOKEN = "VOLCENGINE_VOICE_ACCESS_TOKEN"
MISSING = f"Doubao voice requires {APP_ID} and {ACCESS_TOKEN}"
LIVE_URL = "wss://openspeech.bytedance.com/api/v3/realtime/dialogue"
STT_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"
TTS_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional/sse"
# Volcengine's public protocol constant, common to all dialogue users. This is
# distinct from the profile's App ID and Access Token. Protocol §2.1:
# https://docs.volcengine.com/docs/doubao-voice/end-to-endreal-time-speech-large-model-api-access-document
_DIALOG_APP_KEY = "PlgvMymc7f3tQnJ6"
# websockets logs the entire upgrade request at DEBUG, including custom headers.
_WIRE_LOG = logging.Logger("doubao.voice.websocket", logging.CRITICAL)


def _credentials() -> tuple[str, str]:
    from hermes_cli.config import get_env_value  # health: allow PLC0415 -- config imports voice defaults

    return (str(get_env_value(APP_ID) or "").strip(), str(get_env_value(ACCESS_TOKEN) or "").strip())


def available() -> bool:
    return all(_credentials())


def headers(mode: str, resource: str) -> dict[str, str]:
    app, token = _credentials()
    if not app or not token:
        raise MissingLiveCredential(MISSING)
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", resource):
        raise ValueError("Invalid Doubao resource ID")
    if not all(re.fullmatch(r"[!-~]+", value) for value in (app, token)):
        raise ValueError("Invalid Doubao credentials")
    request_id = str(uuid.uuid4())
    result = {"X-Api-Access-Key": token, "X-Api-Resource-Id": resource}
    if mode == "stt":
        result.update({"X-Api-App-Key": app, "X-Api-Sequence": "-1", "X-Api-Request-Id": request_id,
                       "X-Api-Connect-Id": request_id})
    else:
        result["X-Api-App-Id"] = app
        if mode == "live":
            result.update({"X-Api-App-Key": _DIALOG_APP_KEY, "X-Api-Connect-Id": request_id})
        else:
            result["X-Api-Request-Id"] = request_id
    return result


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # Never replay profile credentials at a Location chosen by a remote peer.
        return exc


@contextlib.asynccontextmanager
async def open_socket(url: str, auth: dict[str, str]):
    """Do not let websockets rediscover proxies after Core selected direct, including loopback."""
    proxy = current_policy().proxy_for(url)
    options = {}
    with contextlib.ExitStack() as cleanup:
        try:
            if proxy and proxy.startswith(("socks5://", "socks5h://")):
                # Frozen builds bundle PySocks, not websockets' optional python-socks dependency.
                import socks  # health: allow PLC0415 -- optional SOCKS transport
                route, dest = urlsplit(proxy), urlsplit(url)
                sock = cleanup.enter_context(socks.socksocket())
                sock.set_proxy(socks.SOCKS5, route.hostname, route.port, rdns=route.scheme == "socks5h",
                               username=unquote(route.username or ""), password=unquote(route.password or ""))
                sock.settimeout(6)
                await asyncio.to_thread(sock.connect, (dest.hostname, dest.port or 443))
                sock.setblocking(False)
                options["sock"] = sock
                proxy = None
            async with _Connect(url, additional_headers=auth, proxy=proxy, ssl=get_shared_ssl_context(),
                                open_timeout=8, close_timeout=1, max_size=MAX_FRAME, compression=None,
                                logger=_WIRE_LOG, **options) as ws:
                yield ws
        except InvalidStatus as exc:
            raise SpeechError(f"Doubao refused HTTP {exc.response.status_code}") from None
        except TimeoutError:
            raise TimeoutError("Doubao connection timed out") from None
        except (OSError, WebSocketException, ImportError, ValueError):
            raise SpeechError("Doubao connection failed") from None
