"""DingTalk platform adapter (Stream Mode via dingtalk-stream; replies via session webhook markdown or AI Cards).
The SDKs install with the plugin (its ``pyproject.toml``). config.yaml ``platforms.dingtalk``: ``enabled``, group gating
(``require_mention``, ``free_response_chats``, ``mention_patterns``, ``allowed_users``/``allowed_chats``) and
``extra.client_id`` / ``extra.client_secret`` (or DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET),
``extra.dm_policy`` (or DINGTALK_DM_POLICY) and ``extra.reactions`` (or DINGTALK_REACTIONS)."""

import asyncio
import inspect
import json
import logging
import os
import re
import shutil
import tempfile
import time
import traceback
import uuid
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

# Optional SDKs: catch broad Exception, not just ImportError — their transitive cryptography
# dependency can raise AttributeError on version skew; a broken optional SDK must degrade gracefully.
try:
    import dingtalk_stream
    from dingtalk_stream import ChatbotMessage
    from dingtalk_stream.frames import CallbackMessage, AckMessage

    DINGTALK_STREAM_AVAILABLE = True
except Exception:
    DINGTALK_STREAM_AVAILABLE = False
    dingtalk_stream = ChatbotMessage = CallbackMessage = None  # type: ignore[assignment]
    AckMessage = type("AckMessage", (), {"STATUS_OK": 200, "STATUS_SYSTEM_EXCEPTION": 500})  # type: ignore[assignment]

try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

try:
    from alibabacloud_dingtalk.card_1_0 import client as dingtalk_card_client, models as dingtalk_card_models
    from alibabacloud_dingtalk.robot_1_0 import client as dingtalk_robot_client, models as dingtalk_robot_models
    from alibabacloud_tea_openapi import models as open_api_models
    from alibabacloud_tea_util import models as tea_util_models

    CARD_SDK_AVAILABLE = True
except Exception:
    CARD_SDK_AVAILABLE = False
    dingtalk_card_client = dingtalk_card_models = dingtalk_robot_client = dingtalk_robot_models = None
    open_api_models = tea_util_models = None

from gateway.config import Platform, PlatformConfig
from gateway.platforms.helpers import MessageDeduplicator, compile_mention_patterns
from gateway.platforms.base import (
    BasePlatformAdapter, SendResult, cache_media_bytes_async, describe_proxy_error,
    env_proxy_for_redaction, read_httpx_body_with_limit, ssrf_redirect_guard,
)
from gateway.platforms.event import MessageEvent
from gateway.platforms._shared import (
    apply_yaml_bridge as _apply_yaml_bridge, decode_json_list_literal as _decode_json_list_literal,
    extra_or_secret as _extra_or_secret, get_scoped_secret as _get_scoped_secret, send_error
)

from ._i18n import t
from .inbound import collect_download_codes, extract_media, extract_quote, extract_text
from .stream import StreamRejected, run_connection


logger = logging.getLogger(__name__)

# ``Platform("dingtalk")`` resolves only once the registry knows the platform (the plugin registers it),
# so the member is looked up at call time, never at import.
PLATFORM_NAME = "dingtalk"

MAX_MESSAGE_LENGTH = 20000
RECONNECT_BACKOFF = [2, 5, 10, 30, 60]
RECONNECT_CIRCUIT_BREAKER_TRIPS = 5  # identical errors escaping start() before the breaker trips
RECONNECT_CIRCUIT_BREAKER_DELAY = 60  # seconds between attempts while tripped: a laptop back online must not stay deaf for 5 minutes
CONNECT_WAIT_S = 15.0  # connect() waits this long for the first connection; a slower one finishes in the background
_STABLE_CONNECTION_S = 60.0  # only a connection that lived this long clears the backoff: a proxy may cut every socket right after the handshake
_CREDENTIAL_REFUSALS_FATAL = 5  # refusals in a row before a bot that was already up gives up: one 401 may pass
_SDK_LOG_REPEAT_WINDOW = 300.0  # identical dingtalk_stream.client records are collapsed within this window


def _is_sdk_incompat(exc: BaseException | None) -> bool:
    """True for #24851: ``websockets.connect`` is not an async CM for this dingtalk-stream.

    The SDK may surface it as the bare TypeError, or as an AttributeError (its ``except``
    clause touches the unloaded ``websockets.exceptions``) chained on that TypeError.
    """
    for _ in range(4):
        if exc is None:
            return False
        if isinstance(exc, TypeError) and "asynchronous context manager" in str(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class _SdkLogGuard(logging.Filter):
    """Collapse repeated dingtalk_stream.client records; never raises on bad format args.

    dingtalk-stream 0.24.3 logs ``logger.exception('unknown exception', e)`` every 3 s from its
    retry loop — a malformed call that also triggers stdlib "--- Logging error ---" tracebacks.
    """

    def __init__(self, on_exception=None, window: float = _SDK_LOG_REPEAT_WINDOW):
        super().__init__()
        self._on_exception, self._window = on_exception, window
        self._seen: dict[tuple, list] = {}  # key -> [last_emitted_monotonic, suppressed_count]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            try:
                msg = record.getMessage()
            except Exception:
                args = record.args if isinstance(record.args, tuple) else (record.args,)
                msg = " ".join(str(x) for x in (record.msg, *args))
                record.msg, record.args = msg, ()
            exc = record.exc_info[1] if record.exc_info else None
            if exc is not None and self._on_exception is not None:
                self._on_exception(exc)
            key = (record.levelno, msg[:500], type(exc).__name__ if exc is not None else None)
            now = time.monotonic()
            entry = self._seen.get(key)
            if entry is not None and now - entry[0] < self._window:
                entry[1] += 1
                return False
            if entry is not None and entry[1]:
                record.msg, record.args = f"{msg} (suppressed {entry[1]} identical repeats)", ()
            if len(self._seen) >= 256:
                self._seen.clear()
            self._seen[key] = [now, 0]
        except Exception:
            pass  # a logging filter must never break the caller
        return True
_SESSION_WEBHOOKS_MAX = 500
_DINGTALK_WEBHOOK_RE = re.compile(r'^https://(?:api|oapi)\.dingtalk\.com/')
_TRUTHY = {"true", "1", "yes", "on"}
_EMOTION_ID = "2659900"
_EMOTION_BG = "im_bg_1"
# recall? -> (TextEmotion model, Request model, Headers model, robot SDK method), resolved on ``dingtalk_robot_models`` at call time.
_EMOTION_SDK = {recall: (f"Robot{v}EmotionRequestTextEmotion", f"Robot{v}EmotionRequest", f"Robot{v}EmotionHeaders", f"robot_{v.lower()}_emotion_with_options_async")
                for recall, v in ((True, "Recall"), (False, "Reply"))}
_NUMBERED_RE = re.compile(r"^\d+\.\s")
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def _csv_set(raw: Any) -> set[str]:
    """Split a list, JSON-list string or comma-separated string into a set of stripped, non-empty items."""
    raw = _decode_json_list_literal(raw)
    parts = raw if isinstance(raw, list) else str(raw).split(",")
    return {str(part).strip() for part in parts if str(part).strip()}


def dingtalk_deps_present() -> bool:
    """PASSIVE registry ``check_fn`` — must never install; credentials are gated separately.

    Registry ``check_fn`` — called from status displays and config loading, so it must never install
    anything. The ACTIVE lazy-installer (``check_dingtalk_requirements``) is registered as
    ``ensure_deps_fn`` and runs from ``create_adapter()`` when this returns False (#79812).
    """
    return DINGTALK_STREAM_AVAILABLE and HTTPX_AVAILABLE


def ensure_dingtalk_deps() -> bool:
    """ACTIVE deps-only check (registry ``ensure_deps_fn``); rebinds module globals. Deliberately does NOT
    check credentials: an ``extra``-configured platform would otherwise be vetoed before ever installing (deadlock).

    Re-imports dingtalk-stream/httpx (installed with the plugin) and rebinds module globals. Deliberately does NOT check credentials
    — ``ensure_deps_fn``'s contract is deps-only ("Returns True once deps are importable"); credentials are
    gated by ``is_connected``/``validate_config``. Otherwise a platform configured via
    ``PlatformConfig.extra`` (which ``_is_connected`` accepts) would pass enablement, reach
    ``create_adapter()``, and have the installer veto on env-var grounds before ever installing —
    re-creating the #79812 deadlock for extra-configured setups.
    """
    global DINGTALK_STREAM_AVAILABLE, dingtalk_stream, ChatbotMessage, CallbackMessage, AckMessage, HTTPX_AVAILABLE, httpx
    global _IncomingHandler
    if DINGTALK_STREAM_AVAILABLE and HTTPX_AVAILABLE:
        return True
    try:  # the SDKs come with the plugin's own dependencies; a missing one stays missing
        import dingtalk_stream as _ds
        import httpx as _httpx
        from dingtalk_stream import ChatbotMessage as _CM
        from dingtalk_stream.frames import CallbackMessage as _CBM, AckMessage as _AM

        # An import before the SDK was available leaves the handler without SDK dispatch.
        handler = _IncomingHandler
        if not issubclass(handler, _ds.ChatbotHandler):
            _IncomingHandler = type(
                "_IncomingHandler",
                (handler, _ds.ChatbotHandler),
                {"__module__": __name__, "__doc__": handler.__doc__},
            )
    except Exception:
        return False
    dingtalk_stream, ChatbotMessage, CallbackMessage, AckMessage, httpx = _ds, _CM, _CBM, _AM, _httpx
    DINGTALK_STREAM_AVAILABLE = HTTPX_AVAILABLE = True
    return True


def _credentials(extra: Optional[dict]) -> tuple:
    """(client_id, client_secret) from PlatformConfig.extra first, then env / scoped secret."""
    extra = extra or {}
    # client_id goes through the same scoped reader as the secret: os.environ holds the DEFAULT
    # profile's app id under multiplex, and pairing it with a secondary's secret authenticates as the wrong app.
    return (extra.get("client_id") or _get_scoped_secret("DINGTALK_CLIENT_ID", ""),
            extra.get("client_secret") or _get_scoped_secret("DINGTALK_CLIENT_SECRET", ""))


def check_dingtalk_requirements() -> bool:
    """Combined deps + credentials check for setup/status callers."""
    return ensure_dingtalk_deps() and all(_credentials(None))


class DingTalkAdapter(BasePlatformAdapter):
    """Stream Mode adapter: the SDK keeps a long-lived WebSocket and messages arrive via a ChatbotHandler
    callback; replies go through the message's session_webhook (httpx) or, with ``card_template_id``, AI Cards."""

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH

    @property
    def SUPPORTS_MESSAGE_EDITING(self) -> bool:
        """Edits only exist with AI Cards; the gateway gates streaming cursor/edit on this."""
        return bool(self._card_template_id and self._card_sdk)

    REQUIRES_EDIT_FINALIZE = SUPPORTS_MESSAGE_EDITING  # AI Cards need an explicit ``finalize=True`` edit to close the streaming indicator

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))
        extra = config.extra or {}
        self._client_id, self._client_secret = _credentials(extra)
        # Group-chat gating; mention state is the SDK's structured ``is_in_at_list``, not text parsing.
        self._mention_patterns: list[re.Pattern] = self._compile_mention_patterns()
        self._dm_policy: str = str(_extra_or_secret(extra, "dm_policy", "DINGTALK_DM_POLICY", "") or "").strip().lower()
        self._sender_by_staff_id: dict[str, str] = {}  # staffId -> encrypted senderId, learned from inbound messages
        self._stream_live = False  # the Stream connection is open (or closed cleanly and reopening)
        self._stream_opened_at: Optional[float] = None  # monotonic time the current attempt opened
        self._stream_settled = asyncio.Event()  # the first connection attempt opened or failed
        self._stream_client = self._stream_task = self._http_client = self._card_sdk = self._robot_sdk = None
        self._robot_code: str = extra.get("robot_code") or self._client_id
        self._dedup = MessageDeduplicator(max_size=1000)
        self._session_webhooks: dict[str, tuple[str, int]] = {}  # chat_id -> (webhook, expired_time_ms)
        self._message_contexts: dict[str, Any] = {}  # chat_id -> last inbound ChatbotMessage (per-chat: no clobber)
        self._staff_ids: dict[str, str] = self._load_staff_ids()
        self._chat_types: dict[str, str] = self._load_chat_types()
        self._card_template_id: Optional[str] = extra.get("card_template_id")
        self._done_emoji_fired: set[str] = set()  # chats whose Done reaction fired this turn; reset per inbound
        # Open streaming cards: chat_id -> {out_track_id: last_content}. ``edit_message(finalize=False)``
        # re-opens a finalized card, so we track them and auto-close as siblings on the next ``send()``.
        self._streaming_cards: dict[str, dict[str, str]] = {}
        self._bg_tasks: set[asyncio.Task] = set()  # fire-and-forget emoji tasks, kept referenced (GC) + cancellable

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Connect to DingTalk via Stream Mode."""
        for ok, problem in ((DINGTALK_STREAM_AVAILABLE, "dingtalk-stream not installed. Reinstall the plugin: hermes plugins update dingtalk"),
                            (HTTPX_AVAILABLE, "httpx not installed (a Hermes core dependency)"),
                            (self._client_id and self._client_secret, "DINGTALK_CLIENT_ID and DINGTALK_CLIENT_SECRET required")):
            if not ok:
                logger.warning("[%s] " + problem, self.name)
                return False
        try:
            self._http_client = self._create_http_client()
            self._stream_client = dingtalk_stream.DingTalkStreamClient(dingtalk_stream.Credential(self._client_id, self._client_secret))
            client = self._stream_client
            client.start = lambda: run_connection(client, self._on_stream_open)  # not the SDK's silent retry loop
            if CARD_SDK_AVAILABLE:
                sdk_config = open_api_models.Config()
                sdk_config.protocol, sdk_config.region_id = "https", "central"
                if self._card_template_id:
                    self._card_sdk = dingtalk_card_client.Client(sdk_config)
                self._robot_sdk = dingtalk_robot_client.Client(sdk_config)  # needed for media download even without cards
                if self._card_template_id:
                    logger.info("[%s] Card SDK initialized with template: %s", self.name, self._card_template_id)
                else:
                    logger.info("[%s] Robot SDK initialized (media download)", self.name)
            self._stream_client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, _IncomingHandler(self, asyncio.get_running_loop()))
            # Before the handshake: it subscribes to the topics registered by then.
            self._wire_plugin_handlers(self._stream_client)
            self._running, self._stream_live, self._credential_refusals = True, False, 0
            self._stream_settled.clear()
            self._stream_task = asyncio.create_task(self._run_stream())
            settled = asyncio.ensure_future(self._stream_settled.wait())
            await asyncio.wait({settled, self._stream_task}, timeout=CONNECT_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
            settled.cancel()
            self._stream_settled.set()  # from here on a fatal error is ours to report, not connect()'s
            if self.has_fatal_error:
                return False
            if self._stream_live:
                logger.info("[%s] Connected via Stream Mode", self.name)
            else:
                self._mark_degraded()
                logger.warning("[%s] Stream connection is not open yet; retrying in the background", self.name)
            return True
        except Exception as e:
            logger.error("[%s] Failed to connect: %s", self.name, e)
            return False

    @property
    def send_path_degraded(self) -> bool:
        return not self._stream_live

    def _on_stream_open(self) -> None:
        self._stream_live, self._stream_opened_at, self._credential_refusals = True, time.monotonic(), 0
        self._mark_connected()
        self._stream_settled.set()

    def _on_stream_failure(self, exc: BaseException) -> bool:
        """Publish why messages are not arriving; True when retrying cannot help (refused credentials)."""
        reason = _redact_access_token(describe_proxy_error(exc, env_proxy_for_redaction("https://api.dingtalk.com")) or str(exc) or type(exc).__name__)
        refused = isinstance(exc, StreamRejected) and exc.credentials
        self._credential_refusals = self._credential_refusals + 1 if refused else 0
        self._stream_live = False
        if refused and (not self._stream_settled.is_set() or self._credential_refusals >= _CREDENTIAL_REFUSALS_FATAL):
            # At once while connect() is waiting; later only when it repeats, so a running bot rides out a passing 401.
            self._set_fatal_error("dingtalk_auth_failed", f"{reason}. Check the DingTalk Client ID and Client Secret.",
                                  retryable=False)
        else:
            self.DEGRADED_STATUS_CODE = "dingtalk_stream_disconnected"
            self.DEGRADED_STATUS_MESSAGE = f"DingTalk is not receiving messages, retrying: {reason}"
            self._mark_degraded()
        self._stream_settled.set()
        return self.has_fatal_error

    async def _run_stream(self) -> None:
        """Run the SDK stream client with auto-reconnection.

        ``start()`` is ``stream.run_connection``: one connection, whose failures reach us.
        ``_SdkLogGuard`` collapses repeated SDK log records, and a dingtalk-stream/websockets
        incompatibility (#24851) becomes a fatal error instead of retrying forever.
        Other errors get exponential backoff (RECONNECT_BACKOFF); after
        RECONNECT_CIRCUIT_BREAKER_TRIPS identical errors in a row the breaker
        trips and stays tripped (silent, RECONNECT_CIRCUIT_BREAKER_DELAY between
        attempts) until the error type changes.
        """
        self._sdk_loop_task = asyncio.current_task()
        sdk_logger = getattr(self._stream_client, "logger", None)
        if not isinstance(sdk_logger, logging.Logger):
            sdk_logger = logging.getLogger("dingtalk_stream.client")
        guard = _SdkLogGuard(self._on_sdk_error)
        sdk_logger.addFilter(guard)
        try:
            await self._run_stream_loop()
        finally:
            sdk_logger.removeFilter(guard)

    async def _run_stream_loop(self) -> None:
        backoff_idx = 0
        consecutive_same_error = 0
        last_error_type: type | None = None
        while self._running:
            opened_at, self._stream_opened_at = None, None
            try:
                logger.debug("[%s] Starting stream client...", self.name)
                await self._stream_client.start()
                opened_at = self._stream_opened_at
            except asyncio.CancelledError:
                if getattr(self, "_fatal_error_code", None) == "dingtalk_stream_error":
                    await self._notify_fatal_error()
                return
            except Exception as e:
                if not self._running:
                    return
                if _is_sdk_incompat(e):
                    self._on_sdk_error(e, cancel=False)
                    if self._stream_settled.is_set():
                        await self._notify_fatal_error()
                    self._stream_settled.set()
                    return  # connect() is still waiting and reports it
                if self._stream_opened_at is not None and time.monotonic() - self._stream_opened_at > _STABLE_CONNECTION_S:
                    # It was up and stayed up: a new outage, not the last one again.
                    backoff_idx, consecutive_same_error, last_error_type = 0, 0, None
                reported_by_connect = not self._stream_settled.is_set()
                if self._on_stream_failure(e):
                    if not reported_by_connect:
                        logger.error("[%s] Stopped: %s", self.name, self.fatal_error_message)
                        await self._notify_fatal_error()
                    return
                error_type = type(e)
                if error_type is last_error_type:
                    consecutive_same_error += 1
                else:
                    consecutive_same_error = 1
                    last_error_type = error_type
                if consecutive_same_error <= RECONNECT_CIRCUIT_BREAKER_TRIPS:
                    logger.warning("[%s] Stream client error: %s", self.name, self.DEGRADED_STATUS_MESSAGE)
                elif consecutive_same_error == RECONNECT_CIRCUIT_BREAKER_TRIPS + 1:
                    logger.error(
                        "[%s] Stream client error repeated %d times: %s — circuit breaker tripped; "
                        "retrying every %ds silently until the error changes.",
                        self.name, consecutive_same_error, self.DEGRADED_STATUS_MESSAGE, RECONNECT_CIRCUIT_BREAKER_DELAY,
                    )
            if not self._running:
                return
            if opened_at is not None and time.monotonic() - opened_at > _STABLE_CONNECTION_S:
                # DingTalk recycles healthy connections routinely: reopen at once.
                backoff_idx, consecutive_same_error, last_error_type = 0, 0, None
                logger.info("[%s] Stream connection recycled by DingTalk, reopening", self.name)
                continue
            if opened_at is not None:
                self._on_stream_failure(ConnectionError("the connection closed soon after opening"))
            if consecutive_same_error > RECONNECT_CIRCUIT_BREAKER_TRIPS:
                await asyncio.sleep(RECONNECT_CIRCUIT_BREAKER_DELAY)
            else:
                delay = RECONNECT_BACKOFF[min(backoff_idx, len(RECONNECT_BACKOFF) - 1)]
                logger.info("[%s] Reconnecting in %ds...", self.name, delay)
                await asyncio.sleep(delay)
                backoff_idx += 1

    def _on_sdk_error(self, exc: BaseException, *, cancel: bool = True) -> None:
        """Called (sync, possibly from the SDK logger) with an SDK exception; hands off on incompat."""
        if not _is_sdk_incompat(exc) or getattr(self, "_fatal_error_code", None) == "dingtalk_stream_error":
            return
        msg = (f"dingtalk-stream cannot open its websocket with the installed websockets package ({exc}). "
               "The dingtalk plugin pins dingtalk-stream==0.24.3 with websockets==15.0.1; reinstall the plugin "
               "so those versions are used (`hermes plugins update dingtalk`, or uninstall and "
               "`hermes plugins install dingtalk`).")
        logger.error("[%s] %s", self.name, msg)
        # Not retryable: only a reinstall + restart fixes it, and connect() returns True before the
        # socket exists, so a gateway reconnect would re-fail every watcher tick forever.
        self._set_fatal_error("dingtalk_stream_error", msg, retryable=False)
        task = getattr(self, "_sdk_loop_task", None)
        if cancel and task is not None and not task.done():
            task.cancel()  # SDK's own retry loop never exits; lands on its next await

    @staticmethod
    def _create_http_client():
        from gateway.platforms._http_client_limits import platform_httpx_limits  # tighter keepalive: idle CLOSE_WAIT drains promptly
        if httpx is None:
            raise RuntimeError("httpx is not installed")
        return httpx.AsyncClient(timeout=30.0, limits=platform_httpx_limits())

    async def _recycle_http_client(self, failed_client: Any) -> Any:
        """Replace *failed_client* so a proxy or network change takes effect (hermes-labs-plugins#166: httpx reads
        the proxies once, at construction). A concurrent caller's replacement, or None after ``disconnect()``, is
        returned as is."""
        if self._http_client is not failed_client:
            return self._http_client
        self._http_client = self._create_http_client()
        await self._quiet(failed_client.aclose(), "[%s] old HTTP client close failed: %s")
        return self._http_client

    async def _post(self, url: str, **kwargs) -> Any:
        """POST, once more on a fresh client when the connection itself failed (nothing was sent then)."""
        client = self._http_client
        if client is None or httpx is None:
            raise RuntimeError("DingTalk is not connected")
        try:
            return await client.post(url, **kwargs)
        except (httpx.ConnectError, httpx.ProxyError) as exc:
            detail = _redact_access_token(describe_proxy_error(exc, env_proxy_for_redaction(url)) or str(exc))
            logger.warning("[%s] Connection error (%s); retrying once on a new HTTP client", self.name, detail)
            client = await self._recycle_http_client(client)
            if client is None:
                raise
            return await client.post(url, **kwargs)

    async def _quiet(self, coro, debug_fmt: str = "", *args) -> None:
        """Await *coro*, swallowing any exception (logged at debug as ``debug_fmt % (name, *args, exc)`` when given)."""
        try:
            await coro
        except Exception as e:
            if debug_fmt:
                logger.debug(debug_fmt, self.name, *args, e)

    async def disconnect(self) -> None:
        """Disconnect from DingTalk."""
        self._running = False
        self._mark_disconnected()
        # Close the websocket first so the stream task sees the disconnect instead of awaiting frames that never arrive.
        websocket = getattr(self._stream_client, "websocket", None) if self._stream_client else None
        if websocket is not None:
            await self._quiet(websocket.close(), "[%s] websocket close during disconnect failed: %s")
        if self._stream_task:
            if hasattr(self._stream_client, "close"):
                await self._quiet(asyncio.to_thread(self._stream_client.close))  # sync close() may block on I/O
            self._stream_task.cancel()
            try:
                await asyncio.wait_for(self._stream_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                logger.debug("[%s] stream task did not exit cleanly during disconnect", self.name)
            self._stream_task = None
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        # Finalize open streaming cards BEFORE the HTTP client closes so they don't stay stuck
        # in streaming state after a gateway restart. Outer try guards the token fetch.
        for _chat_id in list(self._streaming_cards):
            await self._quiet(self._close_streaming_siblings(_chat_id), "[%s] Failed to finalize streaming card on disconnect for %s: %s", _chat_id)
        if self._http_client:
            await self._http_client.aclose()
        self._http_client = self._stream_client = None
        for store in (self._session_webhooks, self._message_contexts, self._streaming_cards, self._done_emoji_fired, self._dedup, self._bg_tasks):
            store.clear()
        logger.info("[%s] Disconnected", self.name)

    def _csv_setting(self, key: str, env_name: str) -> set[str]:
        """List/CSV setting from config.extra[key], falling back to the env var."""
        return _csv_set(_extra_or_secret(self.config.extra, key, env_name, blank_is_unset=False))

    def _dingtalk_require_mention(self) -> bool:
        """Whether group chats require an explicit bot trigger."""
        configured = _extra_or_secret(self.config.extra, "require_mention", "DINGTALK_REQUIRE_MENTION", "false", blank_is_unset=False)
        return configured.lower() in _TRUTHY if isinstance(configured, str) else bool(configured)

    def _dingtalk_allowed_chats(self) -> set[str]:
        """Group chat whitelist; non-empty = hard gate even when @mentioned. DMs never filtered."""
        return self._csv_setting("allowed_chats", "DINGTALK_ALLOWED_CHATS")

    def _compile_mention_patterns(self) -> list[re.Pattern]:
        """Compile optional regex wake-word patterns (config list, or env as JSON / lines / CSV)."""
        patterns = (self.config.extra or {}).get("mention_patterns")
        if patterns is None and (raw := str(_get_scoped_secret("DINGTALK_MENTION_PATTERNS", "") or "").strip()):
            try:
                patterns = json.loads(raw)
            except Exception:
                patterns = [part.strip() for part in raw.splitlines() if part.strip()]
                if not patterns:
                    patterns = [part.strip() for part in raw.split(",") if part.strip()]
        if patterns is None:  # return before touching ``self.name`` on the no-patterns path (historical parity)
            return []
        return compile_mention_patterns(patterns, log_prefix=self.name, platform_label="dingtalk", display_label="DingTalk", logger_=logger)

    def _is_user_allowed(self, sender_id: str, sender_staff_id: str) -> bool:
        """Early drop only; the gateway decides. Read per message: approving a pairing request extends the
        list while we run. Under ``dm_policy: pairing`` strangers pass, so the gateway can offer a code."""
        if self._dm_policy == "pairing":
            return True
        allowed = {item.lower() for item in self._csv_setting("allowed_users", "DINGTALK_ALLOWED_USERS")}
        if not allowed or "*" in allowed:
            return True
        return bool(({(sender_id or "").lower(), (sender_staff_id or "").lower()} - {""}) & allowed)

    def allowlist_user_id_alias(self, entry: str) -> Optional[str]:
        """Gateway hook: the senderId behind an allowlist entry that is a staffId. DingTalk identifies senders by
        an encrypted senderId, while the QR registration and the admin console only show the staffId."""
        return self._sender_by_staff_id.get(str(entry or "").strip())

    def _reactions_enabled(self) -> bool:
        raw = _extra_or_secret(self.config.extra, "reactions", "DINGTALK_REACTIONS", True)
        return raw.strip().lower() in _TRUTHY if isinstance(raw, str) else bool(raw)

    def _message_matches_mention_patterns(self, text: str) -> bool:
        return bool(text and self._mention_patterns) and any(p.search(text) for p in self._mention_patterns)

    def _should_process_message(self, message: ChatbotMessage, text: str, is_group: bool, chat_id: str) -> bool:
        """Group trigger rules (DMs always pass; ``allowed_users`` is enforced earlier): ``allowed_chats`` is a hard
        gate, then any of free_response_chats / require_mention off / @mentioned (SDK ``is_in_at_list``) / wake-word."""
        if not is_group:
            return True
        allowed = self._dingtalk_allowed_chats()
        if allowed and chat_id and chat_id not in allowed:
            return False
        return (
            bool(chat_id and chat_id in self._csv_setting("free_response_chats", "DINGTALK_FREE_RESPONSE_CHATS"))
            or not self._dingtalk_require_mention()
            or bool(getattr(message, "is_in_at_list", False))
            or self._message_matches_mention_patterns(text)
        )

    def _spawn_bg(self, coro) -> None:
        """Start a fire-and-forget coroutine and track it for cleanup."""
        self._bg_tasks.add(task := asyncio.create_task(coro))
        task.add_done_callback(self._bg_tasks.discard)

    async def _close_streaming_siblings(self, chat_id: str) -> None:
        """Finalize open streaming cards for this chat at the start of every ``send()`` — the gateway has no "turn end" signal, so this is what closes lingering tool-progress cards."""
        cards = self._streaming_cards.pop(chat_id, None)
        token = await self._get_access_token() if cards else None
        for out_track_id, last_content in list(cards.items()) if token else ():
            try:
                await self._stream_card_content(out_track_id, token, last_content, finalize=True)
                logger.debug("[%s] AI Card sibling closed: %s", self.name, out_track_id)
            except Exception as e:
                logger.debug("[%s] Sibling close failed for %s: %s", self.name, out_track_id, e)

    def _fire_done_reaction(self, chat_id: str) -> None:
        """Swap 🤔Thinking → 🥳Done on the original user message; idempotent per chat_id."""
        if chat_id in self._done_emoji_fired:
            return
        self._done_emoji_fired.add(chat_id)
        msg = self._message_contexts.get(chat_id)
        msg_id, conversation_id = (getattr(msg, "message_id", None) or "", getattr(msg, "conversation_id", None) or "") if msg else ("", "")
        if not (msg_id and conversation_id):
            return
        async def _swap() -> None:
            await self._send_emotion(msg_id, conversation_id, t("platform.dingtalk.emotion.thinking"), recall=True)
            await self._send_emotion(msg_id, conversation_id, t("platform.dingtalk.emotion.done"), recall=False)
        self._spawn_bg(_swap())

    async def _on_message(self, message: ChatbotMessage) -> None:
        """Process an incoming DingTalk chatbot message."""
        msg_id = getattr(message, "message_id", None) or uuid.uuid4().hex
        if self._dedup.is_duplicate(msg_id):
            return logger.debug("[%s] Duplicate message %s, skipping", self.name, msg_id)
        conversation_id, sender_id, sender_nick, sender_staff_id = (getattr(message, k, "") or "" for k in ("conversation_id", "sender_id", "sender_nick", "sender_staff_id"))
        is_group = str(getattr(message, "conversation_type", "1")) == "2"
        sender_nick = sender_nick or sender_id
        chat_id = conversation_id or sender_id
        if sender_id and sender_staff_id:
            self._sender_by_staff_id[sender_staff_id] = sender_id  # before any authorization check
        if not self._is_user_allowed(sender_id, sender_staff_id):
            return logger.debug("[%s] Dropping message from non-allowlisted user staff_id=%s sender_id=%s", self.name, sender_staff_id, sender_id)
        if not self._should_process_message(message, self._extract_text(message) or "", is_group, chat_id):  # wake-word gate needs text early
            return logger.debug("[%s] Dropping group message that failed mention gate message_id=%s chat_id=%s", self.name, msg_id, chat_id)
        # Per-chat context; reset the Done marker so this message gets its own Thinking→Done cycle.
        if chat_id:
            self._message_contexts[chat_id] = message
            self._done_emoji_fired.discard(chat_id)
            self._remember_staff_id(chat_id, sender_staff_id, is_group=is_group)
        authorized = self._is_sender_authorized(sender_id, "group" if is_group else "dm", chat_id) is not False
        # Only for a sender who will get an answer: "Thinking" followed by silence reads as a hang.
        if conversation_id and authorized:
            self._spawn_bg(self._send_emotion(msg_id, conversation_id, t("platform.dingtalk.emotion.thinking"), recall=False))
        session_webhook = getattr(message, "session_webhook", None) or ""
        if session_webhook and chat_id and _DINGTALK_WEBHOOK_RE.match(session_webhook):
            if len(self._session_webhooks) >= _SESSION_WEBHOOKS_MAX:
                self._session_webhooks.pop(next(iter(self._session_webhooks)))  # evict oldest (dict is non-empty here)
            self._session_webhooks[chat_id] = (session_webhook, getattr(message, "session_webhook_expired_time", 0) or 0)
        if authorized:  # a stranger's attachments are never downloaded
            await self._resolve_media_codes(message)  # download codes -> URLs so vision tools can use them
        text = self._extract_text(message)
        msg_type, media_urls, media_types = self._extract_media(message)
        if media_urls and not authorized:
            text, media_urls, media_types = text or "[附件]", [], []  # still reaches the gateway, which may offer a code
        if media_urls:
            media_urls, media_types = await self._cache_media_locally(media_urls, media_types, message)
        if not text and not media_urls:
            return logger.debug("[%s] Empty message, skipping", self.name)
        source = self.build_source(chat_id=chat_id, chat_name=getattr(message, "conversation_title", None), chat_type="group" if is_group else "dm",
                                   user_id=sender_id, user_name=sender_nick, user_id_alt=sender_staff_id if sender_staff_id else None,
                                   message_id=msg_id)
        create_at = getattr(message, "create_at", None)
        try:
            timestamp = datetime.fromtimestamp(int(create_at) / 1000, tz=UTC) if create_at else datetime.now(tz=UTC)
        except (ValueError, OSError, TypeError):
            timestamp = datetime.now(tz=UTC)
        logger.debug("[%s] Message from %s in %s: %s", self.name, sender_nick, chat_id[:20] if chat_id else "?", text[:80] if text else "(media)")
        await self.handle_message(MessageEvent(text=text, message_type=msg_type, source=source, message_id=msg_id, raw_message=message,
                                               media_urls=media_urls, media_types=media_types, timestamp=timestamp,
                                               **(getattr(message, "hermes_quote", None) or {})))

    _extract_text = staticmethod(extract_text)

    def _extract_media(self, message: ChatbotMessage):
        return extract_media(message)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Send a reply via AI Card (when configured) or DingTalk session webhook markdown."""
        metadata = metadata or {}
        logger.debug("[%s] send() chat_id=%s card_enabled=%s", self.name, chat_id, bool(self._card_template_id and self._card_sdk))
        session_webhook = metadata.get("session_webhook") or (self._get_valid_webhook(chat_id) or ("",))[0]
        if not session_webhook:
            proactive = await self._proactive_push(chat_id, content, metadata=metadata)
            if proactive is not None:
                if not proactive.success:
                    logger.warning("[%s] Proactive send failed for chat_id=%s: %s", self.name, chat_id, proactive.error)
                return proactive
            logger.warning("[%s] No valid session_webhook for chat_id=%s", self.name, chat_id)
            return SendResult(success=False, error="No valid session_webhook available. Reply must follow an incoming message.")
        if not self._http_client:
            return SendResult(success=False, error="HTTP client not initialized")
        current_message = self._message_contexts.get(chat_id)
        # ``reply_to`` is only set by base.py:_send_with_retry for the FINAL reply to an inbound message;
        # tool-progress, commentary and stream first-sends leave it None. It decides (1) finalize-on-create
        # (intermediate cards stay open so edits don't flicker) and (2) whether to fire the Done reaction.
        is_final_reply = reply_to is not None
        if self._card_template_id and current_message and self._card_sdk:
            await self._close_streaming_siblings(chat_id)  # close lingering tool-progress cards before creating a new one
            result = await self._create_and_stream_card(chat_id, current_message, content, finalize=is_final_reply)
            if result and result.success:
                if is_final_reply:
                    self._fire_done_reaction(chat_id)
                else:  # keep open + track so the next send() auto-closes it, or edit_message(finalize=True) does
                    self._streaming_cards.setdefault(chat_id, {})[result.message_id] = content
                return result
            logger.warning("[%s] AI Card send failed, falling back to webhook", self.name)
        logger.debug("[%s] Sending via webhook", self.name)
        payload = {"msgtype": "markdown", "markdown": {"title": "Hermes", "text": self._normalize_markdown(content[: self.MAX_MESSAGE_LENGTH])}}
        try:
            resp = await self._post(session_webhook, json=payload, timeout=15.0)
            refused = _webhook_refusal(resp)
            if refused is None:
                if is_final_reply:
                    self._fire_done_reaction(chat_id)
                return SendResult(success=True, message_id=uuid.uuid4().hex[:12])
            logger.warning("[%s] Session webhook refused the message: %s", self.name, refused)
            # The webhook can die before its stated expiry; the robot API does not depend on it.
            self._session_webhooks.pop(chat_id, None)
            proactive = await self._proactive_push(chat_id, content, metadata=metadata)
            if proactive is not None and proactive.success:
                if is_final_reply:
                    self._fire_done_reaction(chat_id)
                return proactive
            return SendResult(success=False, error=refused)
        except httpx.TimeoutException:
            return SendResult(success=False, error="Timeout sending message to DingTalk")
        except Exception as e:
            detail = _redact_access_token(describe_proxy_error(e, env_proxy_for_redaction(session_webhook)) or str(e))
            logger.error("[%s] Send error: %s", self.name, detail)
            return SendResult(success=False, error=detail)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """DingTalk does not support typing indicators."""

    async def send_image(self, chat_id: str, image_url: str, caption: Optional[str] = None, reply_to: Optional[str] = None, metadata=None) -> SendResult:
        """Render a remote image inline via markdown (session webhook has no native attachments)."""
        image_block = f"![image]({image_url})"
        return await self.send(chat_id=chat_id, content=f"{caption}\n\n{image_block}" if caption else image_block, reply_to=reply_to, metadata=metadata)

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, metadata=None, **kwargs) -> SendResult:
        """Upload to DingTalk media storage and send a native sampleImageMsg."""
        return await self._send_media(chat_id, image_path, "image", caption=caption, reply_to=reply_to, metadata=metadata)

    async def send_multiple_images(self, chat_id: str, images: list, metadata: Optional[dict[str, Any]] = None,
                                   human_delay: float = 0.0) -> SendResult:
        """One image at a time, telling the user about each one that did not arrive: core reports a failed
        file but only logs a failed image, so the user would see nothing at all."""
        delivered, errors = 0, []
        for index, image in enumerate(images):
            if index and human_delay > 0:
                await asyncio.sleep(human_delay)
            result = await super().send_multiple_images(chat_id, [image], metadata=metadata)
            if result.success:
                delivered += 1
                continue
            errors.append(result.error or "image not delivered")
            await self._notify_media_delivery_failure(chat_id, str(image[0]).split("?", 1)[0], metadata=metadata)
        if delivered:
            return SendResult(success=True)
        return SendResult(success=False, error="; ".join(errors) or "no images to send")

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None, file_name: Optional[str] = None, reply_to=None, metadata=None, **kwargs) -> SendResult:
        """Upload to DingTalk media storage and send a native sampleFile."""
        return await self._send_media(
            chat_id, file_path, "file", file_name=file_name, caption=caption, reply_to=reply_to, metadata=metadata)

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, metadata=None, **kwargs) -> SendResult:
        """Upload an MP4 and send a native sampleVideo with millisecond duration and cover."""
        return await self._send_media(chat_id, video_path, "video", caption=caption, reply_to=reply_to, metadata=metadata)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        """Return basic info about a DingTalk conversation."""
        return {"name": chat_id, "type": "group" if "group" in chat_id.lower() else "dm"}

    # --- proactive push (no inbound session webhook) -------------------------------------------

    @staticmethod
    def _cache_file(name: str):
        try:
            from pathlib import Path
            from hermes_constants import get_hermes_home
            return Path(get_hermes_home()) / "cache" / name
        except Exception:
            return None

    def _staff_ids_path(self):
        return self._cache_file("dingtalk_staff_ids.json")

    def _chat_types_path(self):
        return self._cache_file("dingtalk_chat_types.json")

    @staticmethod
    def _load_json_map(path) -> dict[str, str]:
        if not path:
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if v}

    def _load_staff_ids(self) -> dict[str, str]:
        return self._load_json_map(self._staff_ids_path())

    def _load_chat_types(self) -> dict[str, str]:
        return {k: v for k, v in self._load_json_map(self._chat_types_path()).items() if v in {"dm", "group"}}

    @staticmethod
    def _write_json_map(path, data: dict[str, str]) -> None:
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _remember_staff_id(self, chat_id: str, staff_id: str, *, is_group: Optional[bool] = None) -> None:
        if not chat_id:
            return
        if staff_id and self._staff_ids.get(chat_id) != staff_id:
            self._staff_ids[chat_id] = staff_id
            try:
                self._write_json_map(self._staff_ids_path(), self._staff_ids)
            except Exception:
                logger.debug("[%s] Could not persist staff id map", self.name, exc_info=True)
        if is_group is None:
            return
        chat_type = "group" if is_group else "dm"
        if self._chat_types.get(chat_id) != chat_type:
            self._chat_types[chat_id] = chat_type
            try:
                self._write_json_map(self._chat_types_path(), self._chat_types)
            except Exception:
                logger.debug("[%s] Could not persist chat type map", self.name, exc_info=True)

    @staticmethod
    def _normalize_chat_type(raw: Any) -> Optional[str]:
        value = str(raw or "").strip().lower()
        if not value:
            return None
        if value in {"2", "group", "channel", "supergroup"} or value.startswith("group"):
            return "group"
        if value in {"1", "dm", "direct", "private", "user"} or value.startswith("dm"):
            return "dm"
        return None

    def _chat_type_for(self, chat_id: str, metadata: Optional[dict] = None) -> Optional[str]:
        metadata = metadata or {}
        for key in ("chat_type", "conversation_type"):
            kind = self._normalize_chat_type(metadata.get(key))
            if kind:
                return kind
        context = self._message_contexts.get(chat_id)
        if context is not None:
            kind = self._normalize_chat_type(getattr(context, "conversation_type", None))
            if kind:
                return kind
        return self._chat_types.get(chat_id)

    def _configured_staff_id(self) -> str:
        return str((self.config.extra or {}).get("staff_id") or _get_scoped_secret("DINGTALK_STAFF_ID", "") or "")

    def _staff_id_for(self, chat_id: str) -> str:
        """Resolve staffId: cached inbound sender -> per-chat cache -> extra / DINGTALK_STAFF_ID."""
        staff_id = self._staff_ids.get(chat_id, "")
        if not staff_id:
            context = self._message_contexts.get(chat_id)
            staff_id = (getattr(context, "sender_staff_id", "") or "") if context is not None else ""
        return str(staff_id or self._configured_staff_id())

    def _resolve_robot_target(self, chat_id: str, metadata: Optional[dict] = None):
        """Return ``(kind, destination, error)`` for a robot API send.

        A learned sender id is only used for chats known to be DMs. Never guess that an unknown
        conversation is a DM: that could leak a group message into the last sender's DM.
        """
        kind = self._chat_type_for(chat_id, metadata)
        if kind == "group":
            return ("group", chat_id, None) if chat_id else (None, "", "DingTalk group chat id is missing")
        staff_id = self._staff_id_for(chat_id)
        if kind == "dm":
            if staff_id:
                return "dm", staff_id, None
            return (None, "", "DingTalk DM delivery needs a staffId; message the bot once or configure "
                               "extra.staff_id / DINGTALK_STAFF_ID")
        configured = self._configured_staff_id()
        if configured and not self._staff_ids.get(chat_id):
            # Explicit operator configuration is a DM fallback on a cold start with no observed chat.
            return "dm", configured, None
        return (None, "", "DingTalk chat type is unknown; message the bot from this chat once or pass "
                          "metadata['chat_type'] (dm/group)")

    async def _proactive_push(
        self, chat_id: str, content: str, metadata: Optional[dict] = None,
    ) -> Optional[SendResult]:
        """Deliver without a session webhook: groupMessages for groups, batchSend for DMs."""
        text = self._normalize_markdown(content[: self.MAX_MESSAGE_LENGTH])
        if not text.strip() or self._http_client is None:
            return None
        _, _, error = self._resolve_robot_target(chat_id, metadata)
        if error:
            return SendResult(success=False, error=error)
        return await self._robot_message(
            chat_id, "sampleMarkdown", {"title": "Hermes", "text": text}, metadata=metadata)

    # --- local media: upload -> media_id -> robot message ---------------------------------------

    MEDIA_LIMIT_BYTES = 20 * 1024 * 1024
    FILE_TYPES = ("xlsx", "pdf", "zip", "rar", "doc", "docx")

    async def _upload_media(self, path: str, kind: str) -> tuple[Optional[str], Optional[str]]:
        """POST oapi /media/upload -> (media_id, error). ``kind`` is image, file or video."""
        client = self._http_client
        if client is None:
            return None, "DingTalk HTTP client unavailable"
        try:
            if not os.path.isfile(path):
                return None, f"cannot read {path}: not a regular file"
            size = os.path.getsize(path)
        except OSError as exc:
            return None, f"cannot read {path}: {exc}"
        if size > self.MEDIA_LIMIT_BYTES:
            return None, f"{size / 1048576:.1f}MB exceeds DingTalk's 20MB limit"
        token = await self._get_access_token()
        if not token:
            return None, "DingTalk access token unavailable; check credentials and network"
        try:
            content = await asyncio.to_thread(Path(path).read_bytes)  # bytes: a retry re-sends them (size capped above)
            resp = await self._post(
                "https://oapi.dingtalk.com/media/upload",
                params={"access_token": token, "type": kind},
                files={"media": (os.path.basename(path), content, "application/octet-stream")},
                timeout=180.0)
            data = resp.json() if resp.content else {}
        except Exception as exc:
            return None, f"upload failed: {_redact_access_token(str(exc))}"
        if data.get("errcode") == 0 and data.get("media_id"):
            return str(data["media_id"]), None
        return None, f"upload rejected: errcode={data.get('errcode')} {data.get('errmsg')}"

    async def _robot_message(
        self, chat_id: str, msg_key: str, msg_param: dict, metadata: Optional[dict] = None,
    ) -> SendResult:
        """Send one robot message: group -> groupMessages/send, DM -> oToMessages/batchSend."""
        client = self._http_client
        if client is None:
            return SendResult(success=False, error="DingTalk HTTP client unavailable")
        kind, destination, error = self._resolve_robot_target(chat_id, metadata)
        if error:
            return SendResult(success=False, error=error)
        token = await self._get_access_token()
        if not token:
            return SendResult(success=False, error="DingTalk access token unavailable; check credentials and network")
        body = {
            "robotCode": self._robot_code,
            "msgKey": msg_key,
            "msgParam": json.dumps(msg_param, ensure_ascii=False),
        }
        if kind == "group":
            url = "https://api.dingtalk.com/v1.0/robot/groupMessages/send"
            body["openConversationId"] = destination
        else:
            url = "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend"
            body["userIds"] = [destination]
        try:
            resp = await self._post(
                url, json=body, timeout=60.0,
                headers={"x-acs-dingtalk-access-token": token, "Content-Type": "application/json"})
            data = resp.json() if resp.content else {}
            rejected = (data.get("invalidStaffIdList") or data.get("filteredStaffIdList")
                        or data.get("flowControlledStaffIdList"))
            if resp.status_code < 300 and not rejected:
                message_id = str(data.get("processQueryKey") or uuid.uuid4().hex[:12])
                logger.info("[%s] Robot message %s delivered", self.name, msg_key)
                return SendResult(success=True, message_id=message_id)
            detail = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if rejected:
                detail += f" rejected={rejected}"
            logger.warning("[%s] Robot message %s rejected: %s", self.name, msg_key, detail)
            return SendResult(success=False, error=f"{msg_key} rejected: {detail}")
        except Exception as exc:
            return SendResult(success=False, error=f"{msg_key} failed: {_redact_access_token(str(exc))}")

    async def _probe_video(self, path: str) -> Optional[dict]:
        """ffprobe duration (milliseconds), width and height; None when metadata is unusable."""
        ffprobe = os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe")
        if not ffprobe:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                "stream=width,height:format=duration", "-of", "json", path,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await proc.communicate()
            if proc.returncode != 0:
                return None
            info = json.loads(out or b"{}")
            stream = (info.get("streams") or [{}])[0]
            seconds = float((info.get("format") or {}).get("duration") or 0)
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            if seconds <= 0 or width <= 0 or height <= 0:
                return None
            # DingTalk expects milliseconds here; seconds makes the client render a broken 0s video.
            return {"duration": str(round(seconds * 1000)), "width": str(width), "height": str(height)}
        except Exception:
            return None

    async def _extract_cover(self, path: str, out_dir: Optional[str] = None) -> Optional[str]:
        """Extract a JPEG cover at 1s with ffmpeg; sampleVideo needs picMediaId in practice."""
        ffmpeg = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        cover_dir = out_dir or tempfile.mkdtemp(prefix="dt-cover-")
        cover = os.path.join(cover_dir, "cover.jpg")
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-y", "-ss", "1", "-i", path, "-frames:v", "1", "-q:v", "3", cover,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await proc.communicate()
            if proc.returncode != 0:
                return None
            return cover if os.path.isfile(cover) and os.path.getsize(cover) > 0 else None
        except Exception:
            return None

    async def _send_with_caption(
        self, result: SendResult, chat_id: str, caption: Optional[str], *,
        reply_to: Optional[str] = None, metadata: Optional[dict] = None,
    ) -> SendResult:
        caption = (caption or "").strip()
        if not result.success or not caption:
            return result
        caption_result = await self.send(chat_id, caption, reply_to=reply_to, metadata=metadata)
        raw = dict(result.raw_response) if isinstance(result.raw_response, dict) else {}
        if caption_result.success:
            raw["caption_message_id"] = caption_result.message_id
        else:
            raw["caption_error"] = caption_result.error
            logger.warning("[%s] Media delivered, but caption failed: %s", self.name, caption_result.error)
        result.raw_response = raw
        return result

    async def _send_media(
        self, chat_id: str, path: str, kind: str, *, file_name: Optional[str] = None,
        caption: Optional[str] = None, reply_to: Optional[str] = None, metadata: Optional[dict] = None,
    ) -> SendResult:
        """Upload local media and send it through the robot API; never silently alter files."""
        try:
            if not os.path.isfile(path):
                return SendResult(success=False, error=f"cannot read {path}: not a regular file")
            size = os.path.getsize(path)
        except OSError as exc:
            return SendResult(success=False, error=f"cannot read {path}: {exc}")
        if size > self.MEDIA_LIMIT_BYTES:
            return SendResult(
                success=False,
                error=f"{size / 1048576:.1f}MB exceeds DingTalk's 20MB limit ({kind}); compress it first")
        _, _, target_error = self._resolve_robot_target(chat_id, metadata)
        if target_error:
            return SendResult(success=False, error=target_error)
        if kind == "image":
            media_id, error = await self._upload_media(path, "image")
            if not media_id:
                return SendResult(success=False, error=error or "image upload failed")
            result = await self._robot_message(
                chat_id, "sampleImageMsg", {"photoURL": media_id}, metadata=metadata)
            return await self._send_with_caption(
                result, chat_id, caption, reply_to=reply_to, metadata=metadata)
        if kind == "video":
            ext = os.path.splitext(path)[1].lstrip(".").lower()
            if ext != "mp4":
                return SendResult(success=False, error="DingTalk sampleVideo supports only .mp4 videos")
            info = await self._probe_video(path)
            if not info:
                return SendResult(
                    success=False,
                    error="Cannot read video metadata: install ffprobe and use a video with a valid video stream")
            with tempfile.TemporaryDirectory(prefix="dt-cover-") as cover_dir:
                cover = await self._extract_cover(path, cover_dir)
                if not cover:
                    return SendResult(success=False, error="Cannot extract video cover: install ffmpeg")
                media_id, error = await self._upload_media(path, "video")
                if not media_id:
                    return SendResult(success=False, error=error or "video upload failed")
                cover_id, cover_error = await self._upload_media(cover, "image")
                if not cover_id:
                    return SendResult(success=False, error=cover_error or "cover image upload failed")
                result = await self._robot_message(chat_id, "sampleVideo", {
                    "duration": info["duration"], "videoMediaId": media_id, "videoType": "mp4",
                    "picMediaId": cover_id, "height": info["height"], "width": info["width"]},
                    metadata=metadata)
            return await self._send_with_caption(
                result, chat_id, caption, reply_to=reply_to, metadata=metadata)
        name = file_name or os.path.basename(path)
        ext = os.path.splitext(name)[1].lstrip(".").lower()
        if ext not in self.FILE_TYPES:
            return SendResult(
                success=False,
                error=f"DingTalk sampleFile supports only {'/'.join(self.FILE_TYPES)}; got .{ext or '?'}")
        media_id, error = await self._upload_media(path, "file")
        if not media_id:
            return SendResult(success=False, error=error or "file upload failed")
        result = await self._robot_message(
            chat_id, "sampleFile", {"mediaId": media_id, "fileName": name, "fileType": ext},
            metadata=metadata)
        return await self._send_with_caption(
            result, chat_id, caption, reply_to=reply_to, metadata=metadata)

    def _get_valid_webhook(self, chat_id: str) -> Optional[tuple[str, int]]:
        """Get a non-expired session webhook for chat_id (5-minute safety margin)."""
        info = self._session_webhooks.get(chat_id)
        expired_time_ms = info[1] if info else 0
        if expired_time_ms and expired_time_ms > 0 and int(datetime.now(tz=UTC).timestamp() * 1000) + 5 * 60 * 1000 >= expired_time_ms:
            self._session_webhooks.pop(chat_id, None)
            return None
        return info or None

    async def _create_and_stream_card(self, chat_id: str, message: Any, content: str, *, finalize: bool = True) -> Optional[SendResult]:
        """Create, deliver and stream an AI Card; ``finalize=False`` leaves it open for ``edit_message`` by out_track_id."""
        try:
            token = await self._get_access_token()
            if not token:
                return None
            out_track_id, models = f"hermes_{uuid.uuid4().hex[:12]}", dingtalk_card_models
            is_group = str(getattr(message, "conversation_type", "1")) == "2"
            sender_staff_id = getattr(message, "sender_staff_id", "") or ""
            create_request = models.CreateCardRequest(
                card_template_id=self._card_template_id, out_track_id=out_track_id, callback_type="STREAM",
                card_data=models.CreateCardRequestCardData(card_param_map={"content": ""}),
                im_group_open_space_model=models.CreateCardRequestImGroupOpenSpaceModel(support_forward=True),
                im_robot_open_space_model=models.CreateCardRequestImRobotOpenSpaceModel(support_forward=True))
            await self._sdk_call(self._card_sdk.create_card_with_options_async, create_request, models.CreateCardHeaders, token)
            if is_group:
                open_space_id = f"dtv1.card//IM_GROUP.{getattr(message, 'conversation_id', '') or ''}"
                deliver_model = {"im_group_open_deliver_model": models.DeliverCardRequestImGroupOpenDeliverModel(robot_code=self._robot_code)}
            elif sender_staff_id:
                open_space_id = f"dtv1.card//IM_ROBOT.{sender_staff_id}"
                deliver_model = {"im_robot_open_deliver_model": models.DeliverCardRequestImRobotOpenDeliverModel(space_type="IM_ROBOT")}
            else:
                return logger.warning("[%s] AI Card skipped: missing sender_staff_id for DM", self.name)
            deliver_request = models.DeliverCardRequest(out_track_id=out_track_id, user_id_type=1, open_space_id=open_space_id, **deliver_model)
            await self._sdk_call(self._card_sdk.deliver_card_with_options_async, deliver_request, models.DeliverCardHeaders, token)
            await self._stream_card_content(out_track_id, token, content, finalize=finalize)
            logger.info("[%s] AI Card %s: %s", self.name, "created+finalized" if finalize else "created (streaming)", out_track_id)
            return SendResult(success=True, message_id=out_track_id)
        except Exception as e:
            logger.warning("[%s] AI Card create failed: %s\n%s", self.name, e, traceback.format_exc())
            return None

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, finalize: bool = False) -> SendResult:
        """Stream updated content to an AI Card; ``message_id`` is the creating ``send()``'s out_track_id (callers track their own ids so parallel flows on one chat don't interfere)."""
        if not self.SUPPORTS_MESSAGE_EDITING:
            return SendResult(success=False, error="AI Cards are not configured for message editing")
        token = await self._get_access_token() if message_id else None
        if not token:
            return SendResult(success=False, error="message_id required" if not message_id else "No access token")
        try:
            await self._stream_card_content(message_id, token, content, finalize=finalize)
            if finalize:  # canonical "response ended" signal from the stream consumer's final edit
                self._streaming_cards.get(chat_id, {}).pop(message_id, None)
                if not self._streaming_cards.get(chat_id):
                    self._streaming_cards.pop(chat_id, None)
                logger.debug("[%s] AI Card finalized (edit): %s", self.name, message_id)
                self._fire_done_reaction(chat_id)
            else:  # non-final edit reopens the card into streaming state — track for sibling close
                self._streaming_cards.setdefault(chat_id, {})[message_id] = content
            return SendResult(success=True, message_id=message_id)
        except Exception as e:
            logger.warning("[%s] Card edit failed: %s", self.name, e)
            return SendResult(success=False, error=str(e))

    @staticmethod
    async def _sdk_call(method, request, headers_cls, token: str):
        """``await method(request, headers_cls(token), RuntimeOptions())`` — the alibabacloud SDK call shape."""
        return await method(request, headers_cls(x_acs_dingtalk_access_token=token), tea_util_models.RuntimeOptions())

    async def _stream_card_content(self, out_track_id: str, token: str, content: str, finalize: bool = False) -> None:
        """Stream content to an existing AI Card."""
        stream_request = dingtalk_card_models.StreamingUpdateRequest(
            out_track_id=out_track_id, guid=str(uuid.uuid4()), key="content", content=content[: self.MAX_MESSAGE_LENGTH],
            is_full=True, is_finalize=finalize, is_error=False,
        )
        await self._sdk_call(self._card_sdk.streaming_update_with_options_async, stream_request, dingtalk_card_models.StreamingUpdateHeaders, token)

    async def _get_access_token(self) -> Optional[str]:
        """Get access token via the SDK's cached (sync, requests-based) getter."""
        if not self._stream_client:
            return None
        try:
            return await asyncio.to_thread(self._stream_client.get_access_token)
        except Exception as e:
            logger.error("[%s] Failed to get access token: %s", self.name, e)
            return None

    async def _send_emotion(self, open_msg_id: str, open_conversation_id: str, emoji_name: str, *, recall: bool = False) -> None:
        """Add (or recall) an emoji reaction on a message."""
        if not self._robot_sdk or not open_msg_id or not open_conversation_id or not self._reactions_enabled():
            return
        action = "recall" if recall else "reply"
        try:
            token = await self._get_access_token()
            if not token:
                return
            text_emotion_cls, request_cls, headers_cls, sdk_method = _EMOTION_SDK[recall]
            text_emotion = getattr(dingtalk_robot_models, text_emotion_cls)(emotion_id=_EMOTION_ID, emotion_name=emoji_name, text=emoji_name, background_id=_EMOTION_BG)
            request = getattr(dingtalk_robot_models, request_cls)(robot_code=self._robot_code, open_msg_id=open_msg_id, open_conversation_id=open_conversation_id,
                                                                  emotion_type=2, emotion_name=emoji_name, text_emotion=text_emotion)
            await self._sdk_call(getattr(self._robot_sdk, sdk_method), request, getattr(dingtalk_robot_models, headers_cls), token)
            logger.info("[%s] _send_emotion: %s %s on msg=%s", self.name, action, emoji_name, open_msg_id[:24])
        except Exception:
            logger.debug("[%s] _send_emotion %s failed", self.name, action, exc_info=True)

    async def _resolve_media_codes(self, message: ChatbotMessage) -> None:
        """Resolve download codes in the message to real URLs (in place, in parallel)."""
        token = await self._get_access_token()
        if not token:
            return
        robot_code = getattr(message, "robot_code", None) or self._client_id
        pairs = [(getattr(obj, key, None) if hasattr(obj, key) else obj.get(key), obj, key) for obj, key in collect_download_codes(message)]
        tasks = [self._fetch_download_url(code, robot_code, token, obj, key) for code, obj, key in pairs if code]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fetch_download_url(self, code: str, robot_code: str, token: str, obj, key: str) -> None:
        """Fetch the download URL for one code via the robot SDK and write it back to ``obj[key]``."""
        if not self._robot_sdk:
            return logger.warning("[%s] Robot SDK not initialized, cannot resolve media code", self.name)
        try:
            response = await self._sdk_call(self._robot_sdk.robot_message_file_download_with_options_async,
                                            dingtalk_robot_models.RobotMessageFileDownloadRequest(download_code=code, robot_code=robot_code),
                                            dingtalk_robot_models.RobotMessageFileDownloadHeaders, token)
            body = response.body if response else None
            url = getattr(body, "download_url", None) if body else None
            if not body or not url:
                logger.warning("[%s] Failed to download media: empty download_url for code %s (body=%r)", self.name, code, body)
            elif hasattr(obj, key):
                setattr(obj, key, url)
            elif isinstance(obj, dict):
                obj[key] = url
        except Exception as e:
            logger.error("[%s] Error resolving media code %s: %s", self.name, code, e)

    @staticmethod
    def _sniff_image_mime(data: bytes) -> str:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        return ""

    async def _cache_media_locally(
        self, media_urls: list[str], media_types: list[str], message: Any
    ) -> tuple[list[str], list[str]]:
        """Download resolved DingTalk remote media URLs into local cache paths.

        Hermes core native admission requires local absolute paths in ``media_urls``
        and drops remote URLs with a placeholder note.
        """
        from utils.url_safety import create_ssrf_safe_async_client, is_safe_url

        ext_content = (getattr(message, "extensions", None) or {}).get("content")
        default_filename = ext_content.get("fileName", "") if isinstance(ext_content, dict) else ""

        async def _download_one(url: str, mtype: str) -> tuple[str, str]:
            if os.path.isabs(url) or not url.startswith(("http://", "https://")):
                return url, mtype
            if not is_safe_url(url):
                logger.warning("[%s] Blocked unsafe media download URL", self.name)
                return url, mtype
            low = (mtype or "").lower()
            default_kind = (
                "image" if low == "image" or low.startswith("image/")
                else "audio" if low == "audio" or low.startswith("audio/")
                else "video" if low == "video" or low.startswith("video/")
                else None
            )
            limit_kind = default_kind or "document"
            try:
                async with create_ssrf_safe_async_client(
                    timeout=30.0, follow_redirects=True, event_hooks={"response": [ssrf_redirect_guard]},
                ) as client:
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        data = await read_httpx_body_with_limit(response, media_type=limit_kind)
                        resp_ct = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                sniffed = self._sniff_image_mime(data)
                if sniffed:
                    mime = sniffed
                    default_kind = "image"
                elif resp_ct and resp_ct != "application/octet-stream":
                    mime = resp_ct
                elif "/" in low:
                    mime = low
                else:
                    mime = ""
                cached = await cache_media_bytes_async(
                    data, filename=default_filename, mime_type=mime, default_kind=default_kind,
                )
                if cached:
                    logger.info("[%s] Cached inbound %s to %s (%s)", self.name, cached.kind, cached.path, cached.media_type)
                    return cached.path, cached.media_type
                logger.warning("[%s] Downloaded media failed validation (mtype=%s, bytes=%d)", self.name, mtype, len(data))
            except Exception as e:
                # Never the exception text: httpx puts the signed download URL in it.
                status = getattr(getattr(e, "response", None), "status_code", None)
                logger.warning("[%s] Failed to cache inbound media locally: %s from %s", self.name,
                               f"HTTP {status}" if status else type(e).__name__, urlsplit(url).hostname)
            return url, mtype

        padded_types = [media_types[i] if i < len(media_types) else "" for i in range(len(media_urls))]
        results = await asyncio.gather(*(_download_one(u, t) for u, t in zip(media_urls, padded_types)))
        return [r[0] for r in results], [r[1] for r in results]

    @staticmethod
    def _normalize_markdown(text: str) -> str:
        """Work around DingTalk renderer quirks: blank line before numbered lists, dedent ``` fences."""
        lines = text.split("\n")
        out = []
        for i, line in enumerate(lines):
            prev = lines[i - 1].strip() if i > 0 else ""
            if prev and _NUMBERED_RE.match(line.strip()) and not _NUMBERED_RE.match(prev):
                out.append("")
            out.append(line.lstrip() if line.strip().startswith("```") else line)
        return "\n".join(out)


class _IncomingHandler(dingtalk_stream.ChatbotHandler if DINGTALK_STREAM_AVAILABLE else object):
    """ChatbotHandler forwarding to the adapter (SDK >= 0.20: async ``process()`` gets a CallbackMessage ``.data`` dict)."""

    def __init__(self, adapter: DingTalkAdapter, loop: Optional[asyncio.AbstractEventLoop] = None):
        if DINGTALK_STREAM_AVAILABLE:
            super().__init__()
        self._adapter, self._loop = adapter, loop

    def pre_start(self) -> None:
        """No-op hook the SDK calls on every handler before opening the WebSocket (missing → AttributeError)."""
        return

    async def process(self, message: CallbackMessage):
        """Convert to ChatbotMessage, dispatch as a background task, ACK immediately (blocking would stall SDK heartbeats)."""
        try:
            data = json.loads(message.data) if isinstance(message.data, str) else message.data
            chatbot_msg = ChatbotMessage.from_dict(data)
            data = data if isinstance(data, dict) else {}  # backfill fields from_dict() may not map (names vary across SDK versions)
            webhook = data.get("sessionWebhook") or data.get("session_webhook") or ""
            if webhook and not getattr(chatbot_msg, "session_webhook", None):
                chatbot_msg.session_webhook = webhook
            if not getattr(chatbot_msg, "is_in_at_list", False) and data.get("isInAtList"):
                chatbot_msg.is_in_at_list = True
            chatbot_msg.hermes_quote = extract_quote(data)
            asyncio.create_task(self._safe_on_message(chatbot_msg))  # surfaces exceptions in logs instead of losing them
        except Exception:
            logger.exception("[%s] Error preparing incoming message", self._adapter.name)
            return AckMessage.STATUS_SYSTEM_EXCEPTION, "error"
        return AckMessage.STATUS_OK, "OK"

    async def _safe_on_message(self, chatbot_msg: ChatbotMessage) -> None:
        try:
            await self._adapter._on_message(chatbot_msg)
        except Exception:
            logger.exception("[%s] Error processing incoming message", self._adapter.name)


def _standalone_robot_adapter(pconfig, httpx_module):
    """Build a temporary adapter for out-of-process robot API sends, or None without app credentials."""
    extra = getattr(pconfig, "extra", {}) or {}
    if not DINGTALK_STREAM_AVAILABLE or dingtalk_stream is None:
        return None
    client_id, client_secret = _credentials(extra)
    if not (client_id and client_secret):
        return None
    try:
        cfg = pconfig if isinstance(pconfig, PlatformConfig) else PlatformConfig(enabled=True, extra=dict(extra))
        adapter = DingTalkAdapter(cfg)
        adapter._stream_client = dingtalk_stream.DingTalkStreamClient(
            dingtalk_stream.Credential(client_id, client_secret))
        adapter._http_client = httpx_module.AsyncClient(timeout=30.0)
        return adapter
    except Exception:
        logger.debug("[DingTalk] Could not initialize standalone robot client", exc_info=True)
        return None


async def _standalone_send_via_robot(adapter, chat_id, message, media_files, force_document):
    """Send media (then optional text) through a temporary live-adapter shape."""
    last_result = None
    total = len(media_files)
    for index, entry in enumerate(media_files, 1):
        if isinstance(entry, (tuple, list)):
            path = str(entry[0]) if entry else ""
            is_voice = bool(entry[1]) if len(entry) > 1 else False
        else:
            path, is_voice = str(entry), False
        if not path or not os.path.isfile(path):
            return send_error(f"DingTalk media file {index}/{total} not found: {path or '<empty>'}")
        ext = os.path.splitext(path)[1].lower()
        if force_document or is_voice:
            result = await adapter.send_document(chat_id, path)
        elif ext in _IMAGE_EXTS:
            result = await adapter.send_image_file(chat_id, path)
        elif ext in _VIDEO_EXTS:
            result = await adapter.send_video(chat_id, path)
        else:
            result = await adapter.send_document(chat_id, path)
        if not result.success:
            return send_error(
                f"DingTalk media send failed after {index - 1}/{total} files: {result.error or 'unknown error'}")
        last_result = result
    message_id = last_result.message_id if last_result is not None else None
    warnings = []
    if message and message.strip():
        text_result = await adapter.send(chat_id, message)
        if text_result.success:
            message_id = text_result.message_id or message_id
        else:
            warnings.append(f"Media delivered, but accompanying text failed: {text_result.error or 'unknown error'}")
    result = {
        "success": True, "platform": "dingtalk", "chat_id": chat_id,
        "message_id": message_id, "media_delivered": True,
    }
    if warnings:
        result["warnings"] = warnings
    return result


async def _standalone_send(pconfig, chat_id, message, *, thread_id=None, media_files=None, force_document=False):
    """Out-of-process delivery (standalone_sender_fn, cron/send_message).

    Prefer the Robot OpenAPI with the plugin's app credentials (media upload and/or proactive push);
    keep the static robot webhook as the text-only fallback for DINGTALK_WEBHOOK_URL setups.
    """
    try:
        import httpx
    except ImportError:
        return send_error("httpx not installed")
    # Scoped: the webhook URL carries the robot's access_token and IS the delivery target — a raw
    # environ read would post a secondary profile's cron output to the default profile's robot.
    extra = getattr(pconfig, "extra", {}) or {}
    webhook_url = extra.get("webhook_url") or _get_scoped_secret("DINGTALK_WEBHOOK_URL", "")
    media_files = list(media_files or [])
    adapter = _standalone_robot_adapter(pconfig, httpx)
    if adapter is not None:
        try:
            if media_files:
                return await _standalone_send_via_robot(adapter, chat_id, message, media_files, force_document)
            if message and message.strip():
                result = await adapter.send(chat_id, message)
                if result.success:
                    return {
                        "success": True, "platform": "dingtalk", "chat_id": chat_id,
                        "message_id": result.message_id,
                    }
                if not webhook_url:
                    return send_error(result.error or "DingTalk proactive send failed")
        finally:
            client = getattr(adapter, "_http_client", None)
            close = getattr(client, "aclose", None)
            if callable(close):
                maybe_awaitable = close()
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable
    if media_files:
        return send_error(
            "DingTalk media delivery needs DINGTALK_CLIENT_ID + DINGTALK_CLIENT_SECRET and a known chat/staff target")
    if not webhook_url:
        return send_error(
            "DingTalk not configured. Set DINGTALK_CLIENT_ID + DINGTALK_CLIENT_SECRET with a known chat/staff target, "
            "or DINGTALK_WEBHOOK_URL / platforms.dingtalk.extra.webhook_url.")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(webhook_url, json={"msgtype": "text", "text": {"content": message}})
            resp.raise_for_status()
            data = resp.json()
        if data.get("errcode", 0) != 0:
            return send_error(f"DingTalk API error: {data.get('errmsg', 'unknown')}")
        return {"success": True, "platform": "dingtalk", "chat_id": chat_id}
    except Exception as e:  # httpx reads HTTPS_PROXY itself: the text may echo it
        # The webhook URL carries the robot's access_token; the error text may echo it.
        return send_error(_redact_access_token(
            f"DingTalk send failed: {describe_proxy_error(e, env_proxy_for_redaction(webhook_url)) or e}"))


_ACCESS_TOKEN_RE = re.compile(r"(access_token|session|ticket)\s*=\s*[^&#\s,;'\"]+", re.IGNORECASE)


def _webhook_refusal(resp: Any) -> Optional[str]:
    """Why a session webhook did not take the message, or None. DingTalk refuses with HTTP 200 + ``errcode``."""
    if resp.status_code >= 300:
        return f"HTTP {resp.status_code}: {resp.text[:200]}"
    try:
        data = resp.json()
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("errcode"), int) and data["errcode"] != 0:
        return f"errcode {data['errcode']}: {str(data.get('errmsg') or '')[:200]}"
    return None


def _redact_access_token(text: str) -> str:
    """``access_token=<value>`` -> ``access_token=***`` (the robot webhook's credential)."""
    return _ACCESS_TOKEN_RE.sub(r"\1=***", text)


def interactive_setup() -> None:
    """Configure DingTalk — QR scan (recommended) or manual credential entry."""
    from hermes_cli.config import save_env_value
    from hermes_cli.setup import prompt_choice
    from hermes_cli.cli_output import prompt, print_header, print_success, print_warning
    from hermes_cli.gateway_setup_wizard import confirm_reconfigure
    print_header("DingTalk")
    if not confirm_reconfigure("DingTalk", "DINGTALK_CLIENT_ID"):
        return
    choices = ["QR Code Scan (Recommended, auto-obtain Client ID and Client Secret)", "Manual Input (Client ID and Client Secret)"]
    result = None
    if prompt_choice("Choose setup method", choices, default=0) == 0:
        try:
            from .dingtalk_auth import dingtalk_qr_auth
            result = dingtalk_qr_auth()
            if result is None:
                print_warning("QR auth incomplete, falling back to manual input.")
        except ImportError as exc:
            print_warning(f"QR auth module failed to load ({exc}), falling back to manual input.")
        if result is not None:
            for key, value in zip(("DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET"), result):
                save_env_value(key, value)
            _allow_scanner(result[2], save_env_value)
            return print_success("DingTalk configured via QR scan!")
    _manual_credential_entry(prompt, save_env_value, print_success)


def _allow_scanner(staff_id: Optional[str], save_env_value) -> None:
    """Whoever scanned owns the bot: admit them without a pairing code, and let others still ask for one."""
    if not staff_id:
        return
    current = sorted(_csv_set(_get_scoped_secret("DINGTALK_ALLOWED_USERS", "") or ""))
    if staff_id not in current:
        save_env_value("DINGTALK_ALLOWED_USERS", ",".join([*current, staff_id]))
    if not current:  # an existing list keeps its own policy for strangers
        save_env_value("DINGTALK_DM_POLICY", "pairing")


def _manual_credential_entry(prompt, save_env_value, print_success) -> None:
    client_id = prompt("DingTalk Client ID (app key)")
    if not client_id:
        return
    save_env_value("DINGTALK_CLIENT_ID", client_id)
    if client_secret := prompt("DingTalk Client Secret", password=True):
        save_env_value("DINGTALK_CLIENT_SECRET", client_secret)
    print_success("DingTalk credentials saved")


def _nested_allowed_users(yaml_cfg: dict, dingtalk_cfg: dict):
    """Allowlist from ``extra.allowed_users``: this block's own extra first, then ``gateway.platforms.dingtalk.extra`` and ``platforms.dingtalk.extra``."""
    _gw = yaml_cfg.get("gateway")
    containers = (_gw.get("platforms") if isinstance(_gw, dict) else None, yaml_cfg.get("platforms"))
    for holder in (dingtalk_cfg, *(c.get("dingtalk") if isinstance(c, dict) else None for c in containers)):
        _extra = holder.get("extra") if isinstance(holder, dict) else None
        if isinstance(_extra, dict) and _extra.get("allowed_users") is not None:
            return _extra.get("allowed_users")
    return None


_YAML_BRIDGE = (  # (yaml key, env var, kind) for apply_yaml_bridge
    ("require_mention", "DINGTALK_REQUIRE_MENTION", "lower"), ("mention_patterns", "DINGTALK_MENTION_PATTERNS", "json"),
    ("free_response_chats", "DINGTALK_FREE_RESPONSE_CHATS", "csv"), ("allowed_chats", "DINGTALK_ALLOWED_CHATS", "csv"),
    ("allowed_users", "DINGTALK_ALLOWED_USERS", "csv"),
)


def _apply_yaml_config(yaml_cfg: dict, dingtalk_cfg: dict) -> dict | None:
    """``apply_yaml_config_fn`` (#24849): config.yaml dingtalk: keys → DINGTALK_* env (env wins; skipped under a
    multiplexed secondary profile's scope) + ``PlatformConfig.extra``. The docs put the allowlist at
    ``gateway.platforms.dingtalk.extra.allowed_users`` but gateway authz only consults DINGTALK_ALLOWED_USERS,
    so nested-only allowlists are bridged too."""
    cfg = dict(dingtalk_cfg)
    if cfg.get("allowed_users") is None:
        cfg["allowed_users"] = _nested_allowed_users(yaml_cfg, dingtalk_cfg)
    return _apply_yaml_bridge(cfg, _YAML_BRIDGE)


def _is_connected(config) -> bool:
    """Connected when client_id + client_secret are present (PlatformConfig.extra first, then env)."""
    return all(_credentials(getattr(config, "extra", {})))
