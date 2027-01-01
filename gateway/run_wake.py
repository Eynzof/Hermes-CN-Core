"""System-wake and network-recovery handler for GatewayRunner.

After host sleep/resume (e.g. macOS lid open) or a network switch, long-lived
IM connections can sit silently half-open until their next heartbeat timeout
(~2 minutes), and failed platforms can remain parked in exponential reconnect
backoff (up to 300s).

``wake_gateway_runner(runner)`` executes a debounced, bounded recovery pass:
1. Resets backoff timers for queued primary/secondary reconnect entries and
   broadcast-wakes sleeping reconnect watchers immediately.
2. Runs a bounded liveness probe across live IM adapters (invoking optional
   ``on_system_wake`` / ``check_health`` / ``health_check`` hooks and inspecting
   ``is_connected`` / ``send_path_degraded`` / retryable fatal state), kicking
   an immediate reconnect for unhealthy adapters while leaving healthy ones and
   non-IM local server adapters untouched.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import os
import time
from typing import Any, Callable, Optional

from gateway.run_adapters_recovery import adapter_fatal_retryable

logger = logging.getLogger("gateway.run")

WAKE_DEBOUNCE_SECONDS = 2.0
_ADAPTER_WAKE_TIMEOUT_S = 5.0
_VERB_WAIT_TIMEOUT_S = 8.0
# Local/inbound server adapters have no outbound IM long connection to re-probe.
_NON_IM_PLATFORMS = frozenset({"local", "api_server", "webhook"})


def _wake_waiter(runner: Any) -> asyncio.Event:
    """Return the current broadcast wake Event for ``runner`` on the running loop."""
    loop = asyncio.get_running_loop()
    event = getattr(runner, "_reconnect_wake_event", None)
    event_loop = getattr(runner, "_reconnect_wake_loop", None)
    if event is None or event_loop is not loop:
        event = asyncio.Event()
        runner._reconnect_wake_event = event
        runner._reconnect_wake_loop = loop
    return event


def signal_reconnect_wake(runner: Any) -> None:
    """Broadcast-wake all primary and secondary reconnect sleepers on ``runner``.

    Swapping in a fresh Event after setting the old one ensures every concurrent
    sleeper awaiting the old Event wakes up without racing over ``clear()``.
    """
    runner._reconnect_wake_epoch = int(getattr(runner, "_reconnect_wake_epoch", 0)) + 1
    old = getattr(runner, "_reconnect_wake_event", None)
    if old is not None:
        old.set()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        runner._reconnect_wake_event = None
        runner._reconnect_wake_loop = None
        return
    runner._reconnect_wake_event = asyncio.Event()
    runner._reconnect_wake_loop = loop


async def sleep_or_wake(runner: Any, delay: float) -> bool:
    """Sleep for ``delay`` seconds; return True early if ``signal_reconnect_wake`` fires.

    Uses ``asyncio.sleep(delay)`` for the timer leg so tests that monkeypatch
    ``asyncio.sleep`` keep driving simulated clocks deterministically.
    """
    if delay <= 0:
        await asyncio.sleep(delay)
        return False
    event = _wake_waiter(runner)
    if event.is_set():
        return True
    sleep_task = asyncio.create_task(asyncio.sleep(delay))
    wake_task = asyncio.create_task(event.wait())
    try:
        done, pending = await asyncio.wait(
            {sleep_task, wake_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        sleep_task.cancel()
        wake_task.cancel()
        await asyncio.gather(sleep_task, wake_task, return_exceptions=True)
        raise
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    if sleep_task in done and not sleep_task.cancelled():
        sleep_task.result()
    return wake_task in done and not wake_task.cancelled()


async def wait_reconnect_idle(
    runner: Any,
    seconds: int,
    *,
    until_queued: bool = False,
    monotonic: Callable[[], float] = time.monotonic,
    discount_fn: Optional[Callable[..., Any]] = None,
) -> bool:
    """Sleep in 1s steps for the primary reconnect watcher, breaking early on wake or queue."""
    for _ in range(seconds):
        if not runner._running:
            return False
        if until_queued and runner._failed_platforms:
            break
        step_from = monotonic()
        woken = await sleep_or_wake(runner, 1)
        if until_queued and discount_fn is not None:
            discount_fn(runner._failed_platforms.values(), step_from, 1)
        if woken:
            break
    return True


def _reset_primary_backoff(runner: Any) -> list[str]:
    """Reset backoff timers for all non-paused queued primary platforms."""
    reset: list[str] = []
    failed = getattr(runner, "_failed_platforms", None)
    if not isinstance(failed, dict):
        return reset
    for platform, info in list(failed.items()):
        if not isinstance(info, dict) or info.get("paused"):
            continue
        info["attempts"] = 0
        info["next_retry"] = 0.0
        info["retry_now"] = True
        reset.append(getattr(platform, "value", str(platform)))
    if reset:
        ensure = getattr(runner, "_ensure_reconnect_watcher_running", None)
        if callable(ensure):
            ensure()
    return reset


def _collect_secondary_failed_labels(runner: Any) -> list[str]:
    """List ``<profile>:<platform>`` keys currently waiting in secondary reconnect loops."""
    labels: list[str] = []
    pending = getattr(runner, "_profile_failed_platforms", None)
    if not isinstance(pending, dict):
        return labels
    for profile_name, platform_map in list(pending.items()):
        if not isinstance(platform_map, dict):
            continue
        for platform in list(platform_map):
            labels.append(f"{profile_name}:{getattr(platform, 'value', str(platform))}")
    return labels


def _iter_live_im_adapters(runner: Any) -> list[tuple[str, Any, Any, Optional[str]]]:
    """Collect ``(label, platform, adapter, profile_name)`` for all live IM adapters."""
    items: list[tuple[str, Any, Any, Optional[str]]] = []
    primary = getattr(runner, "adapters", None)
    if isinstance(primary, dict):
        for platform, adapter in list(primary.items()):
            pvalue = getattr(platform, "value", str(platform))
            if adapter is None or pvalue in _NON_IM_PLATFORMS:
                continue
            items.append((pvalue, platform, adapter, None))
    secondary = getattr(runner, "_profile_adapters", None)
    if isinstance(secondary, dict):
        for profile_name, platform_map in list(secondary.items()):
            if not isinstance(platform_map, dict):
                continue
            for platform, adapter in list(platform_map.items()):
                pvalue = getattr(platform, "value", str(platform))
                if adapter is None or pvalue in _NON_IM_PLATFORMS:
                    continue
                items.append((f"{profile_name}:{pvalue}", platform, adapter, str(profile_name)))
    return items


async def _invoke_bounded(fn: Callable[[], Any], timeout: float) -> Any:
    """Invoke a sync or async zero-arg callable with a bounded await."""
    result = fn()
    if inspect.isawaitable(result):
        return await asyncio.wait_for(result, timeout=timeout)
    return result


def _mark_retryable_wake_error(adapter: Any) -> None:
    """Stamp a retryable error on ``adapter`` when none is set yet."""
    if getattr(adapter, "has_fatal_error", False):
        return
    setter = getattr(adapter, "_set_fatal_error", None)
    if callable(setter):
        setter("system_wake_reconnect", "Reconnecting after system wake", retryable=True)


async def _kick_unhealthy_adapter(
    runner: Any,
    label: str,
    platform: Any,
    adapter: Any,
    profile_name: Optional[str],
    timeout: float,
) -> bool:
    """Trigger immediate reconnect for an unhealthy live adapter; True if kicked."""
    reconnect_fn = getattr(adapter, "force_reconnect", None) or getattr(adapter, "_force_reconnect", None)
    if callable(reconnect_fn):
        try:
            await _invoke_bounded(reconnect_fn, timeout)
            return True
        except (TimeoutError, OSError, RuntimeError):
            logger.debug("Wake force_reconnect failed for %s", label, exc_info=True)
            return False

    if profile_name is None:
        handler = getattr(runner, "_handle_adapter_fatal_error", None)
        platforms_cfg = getattr(getattr(runner, "config", None), "platforms", None)
        if callable(handler) and isinstance(platforms_cfg, dict) and platform in platforms_cfg:
            _mark_retryable_wake_error(adapter)
            await asyncio.wait_for(handler(adapter), timeout=timeout)
            failed = getattr(runner, "_failed_platforms", None)
            if isinstance(failed, dict) and isinstance(failed.get(platform), dict):
                failed[platform]["attempts"] = 0
                failed[platform]["next_retry"] = 0.0
                failed[platform]["retry_now"] = True
                signal_reconnect_wake(runner)
            return True
        return False

    handler = getattr(runner, "_handle_profile_adapter_fatal_error", None)
    if callable(handler):
        _mark_retryable_wake_error(adapter)
        await asyncio.wait_for(handler(profile_name, platform, adapter), timeout=timeout)
        return True
    return False


async def _probe_one_adapter(
    runner: Any,
    label: str,
    platform: Any,
    adapter: Any,
    profile_name: Optional[str],
    timeout: float,
) -> tuple[str, bool]:
    """Probe one live adapter on wake; returns ``(label, reconnected)``."""
    has_fatal = bool(getattr(adapter, "has_fatal_error", False))
    if has_fatal and not adapter_fatal_retryable(adapter):
        return label, False  # a wake must not replace a permanent error with a retryable one

    on_wake = getattr(adapter, "on_system_wake", None)
    if callable(on_wake):
        try:
            outcome = await _invoke_bounded(on_wake, timeout)
            reconnected = bool(outcome.get("reconnected")) if isinstance(outcome, dict) else bool(outcome)
            return label, reconnected
        except (TimeoutError, OSError, RuntimeError):
            logger.debug("Adapter on_system_wake failed for %s", label, exc_info=True)
            return label, False

    healthy = True
    health_fn = getattr(adapter, "check_health", None) or getattr(adapter, "health_check", None)
    if callable(health_fn):
        try:
            healthy = bool(await _invoke_bounded(health_fn, timeout))
        except (TimeoutError, OSError, RuntimeError):
            logger.debug("Wake health check failed for %s", label, exc_info=True)
            healthy = False

    connected = bool(getattr(adapter, "is_connected", True))
    degraded = bool(getattr(adapter, "send_path_degraded", False))
    if healthy and connected and not degraded and not has_fatal:
        return label, False

    try:
        kicked = await _kick_unhealthy_adapter(runner, label, platform, adapter, profile_name, timeout)
    except (TimeoutError, OSError, RuntimeError):
        logger.debug("Wake reconnect kick failed for %s", label, exc_info=True)
        kicked = False
    return label, kicked


async def wake_gateway_runner(
    runner: Any,
    *,
    debounce_seconds: float = WAKE_DEBOUNCE_SECONDS,
    now_fn: Callable[[], float] = time.monotonic,
    adapter_timeout: float = _ADAPTER_WAKE_TIMEOUT_S,
) -> dict[str, Any]:
    """Run one debounced system-wake liveness probe and backoff reset on ``runner``."""
    now = now_fn()
    last = getattr(runner, "_last_wake_monotonic", None)
    if last is not None and debounce_seconds > 0 and (now - float(last)) < debounce_seconds:
        return {
            "ok": True,
            "gateway_running": True,
            "debounced": True,
            "pid": os.getpid(),
        }
    runner._last_wake_monotonic = now

    backoff_reset = _reset_primary_backoff(runner) + _collect_secondary_failed_labels(runner)
    signal_reconnect_wake(runner)

    live_items = _iter_live_im_adapters(runner)
    probed: list[str] = []
    reconnected: list[str] = []
    if live_items:
        results = await asyncio.gather(
            *(
                _probe_one_adapter(runner, label, platform, adapter, profile_name, adapter_timeout)
                for label, platform, adapter, profile_name in live_items
            ),
            return_exceptions=True,
        )
        for item, res in zip(live_items, results):
            label = item[0]
            if isinstance(res, BaseException):
                logger.debug("Wake probe error for %s: %s", label, res)
                probed.append(label)
                continue
            probed.append(res[0])
            if res[1]:
                reconnected.append(res[0])

    logger.info(
        "Gateway wake handled: probed=%s reconnected=%s backoff_reset=%s",
        probed, reconnected, backoff_reset,
    )
    return {
        "ok": True,
        "gateway_running": True,
        "debounced": False,
        "probed": probed,
        "reconnected": reconnected,
        "backoff_reset": backoff_reset,
        "pid": os.getpid(),
    }


def wake_gateway_verb(runner: Any, loop: asyncio.AbstractEventLoop) -> Callable[..., dict[str, Any]]:
    """Control-socket ``wake`` handler marshalled onto the gateway event loop."""

    def _handler(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        del params
        future = asyncio.run_coroutine_threadsafe(wake_gateway_runner(runner), loop)
        try:
            return future.result(timeout=_VERB_WAIT_TIMEOUT_S)
        except concurrent.futures.TimeoutError:
            return {
                "ok": True,
                "gateway_running": True,
                "debounced": False,
                "pending": True,
                "pid": os.getpid(),
            }

    return _handler
