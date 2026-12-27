"""[CN-fork] P-208: wakeable API retry backoff helpers and structured retry countdown metadata."""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from agent.interrupt_control import _retry_lock_ctx, get_retry_now_event, get_retry_waiting_event
from gateway.warning_notifications import RetryWaitText

logger = logging.getLogger("agent.conversation_loop")
_REAL_TIME_SLEEP = time.sleep
_RETRY_WAIT_POLL_SLICE_S = 0.05
_PATCHED_SLEEP_SLICE_S = 0.2


def _is_interrupt_requested(agent: Any) -> bool:
    """True only for an actual truthy flag, never a MagicMock/``__getattr__`` callable stub."""
    value = getattr(agent, "_interrupt_requested", False)
    return bool(value) and not callable(value)


def retry_countdown_fields(
    wait_time: float,
    *,
    attempt: Optional[int],
    max_attempts: Optional[int],
    can_retry_now: bool = True,
) -> dict[str, Any]:
    """Build structured retry countdown metadata for ``status.update`` and ``turn.phase``."""
    wait_s = max(0.0, float(wait_time))
    return {
        "attempt": attempt,
        "max_attempts": max_attempts,
        "retry_in_s": round(wait_s, 1),
        "retry_at_ms": int((time.time() + wait_s) * 1000),
        "can_retry_now": can_retry_now,
    }


def emit_retry_wait_events(
    agent: Any,
    wait_text: str,
    *,
    phase: str,
    wait_time: float,
    attempt: Optional[int],
    max_attempts: Optional[int],
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """Emit structured retry countdown fields on both ``status.update`` and ``turn.phase``."""
    meta = retry_countdown_fields(wait_time, attempt=attempt, max_attempts=max_attempts, can_retry_now=True)
    emit_wait = getattr(agent, "_emit_diagnostic_wait", None)
    if callable(emit_wait):
        emit_wait(RetryWaitText(wait_text, **meta))
    emit_phase = getattr(agent, "_emit_phase", None)
    if callable(emit_phase):
        emit_phase(phase, **meta, reason=reason)
    return meta


def emit_retry_starting_phase(agent: Any) -> None:
    """Clear active retry-wait state in live UIs as the next attempt begins."""
    emit_phase = getattr(agent, "_emit_phase", None)
    if callable(emit_phase):
        emit_phase("connecting", model=getattr(agent, "model", None), can_retry_now=False)


def wait_retry_backoff(
    agent: Any,
    wait_time: float,
    *,
    activity_label: str,
    honor_patched_sleep: bool = False,
) -> str:
    """Wait up to ``wait_time`` seconds, waking immediately on ``session.retry_now`` (<50ms)
    or ``agent._interrupt_requested``. Returns ``"interrupted"``, ``"woken"``, or ``"elapsed"``."""
    retry_event = get_retry_now_event(agent)
    waiting_event = get_retry_waiting_event(agent)
    with _retry_lock_ctx(agent):
        retry_event.clear()
        waiting_event.set()
    try:
        wait_s = max(0.0, float(wait_time))
        if honor_patched_sleep and time.sleep is not _REAL_TIME_SLEEP:
            if _is_interrupt_requested(agent):
                return "interrupted"
            time.sleep(wait_time)
            if _is_interrupt_requested(agent):
                return "interrupted"
            if retry_event.is_set():
                retry_event.clear()
                return "woken"
            return "elapsed"
        if wait_s <= 0:
            return "elapsed"
        sleep_end = time.time() + wait_s
        next_touch = time.monotonic() + 30.0
        while True:
            remaining = sleep_end - time.time()
            if remaining <= 0:
                return "elapsed"
            if _is_interrupt_requested(agent):
                return "interrupted"
            if retry_event.is_set():
                retry_event.clear()
                logger.info(
                    "%sRetry wait woken early by retry_now (%s)",
                    getattr(agent, "log_prefix", ""),
                    activity_label,
                )
                return "woken"
            if time.sleep is not _REAL_TIME_SLEEP:
                time.sleep(_PATCHED_SLEEP_SLICE_S)
                woken = False
            else:
                woken = retry_event.wait(timeout=min(_RETRY_WAIT_POLL_SLICE_S, remaining))
            if _is_interrupt_requested(agent):
                return "interrupted"
            if woken or retry_event.is_set():
                retry_event.clear()
                logger.info(
                    "%sRetry wait woken early by retry_now (%s)",
                    getattr(agent, "log_prefix", ""),
                    activity_label,
                )
                return "woken"
            now_mono = time.monotonic()
            if now_mono >= next_touch:
                next_touch = now_mono + 30.0
                touch = getattr(agent, "_touch_activity", None)
                if callable(touch):
                    touch(f"{activity_label}, {max(0, int(sleep_end - time.time()))}s remaining")
    finally:
        with _retry_lock_ctx(agent):
            waiting_event.clear()
            retry_event.clear()


def run_primary_recovery_wait(
    agent: Any,
    wait_time: float,
    *,
    retry_count: int,
    max_retries: int,
    error_type: str,
) -> None:
    """Emit retry countdown events and wait wakeably before the final primary-transport attempt."""
    emit_retry_wait_events(
        agent,
        f"⏳ waiting on provider — retrying in {wait_time:.0f}s (attempt {retry_count}/{max_retries})",
        phase="retrying",
        wait_time=wait_time,
        attempt=retry_count,
        max_attempts=max_retries,
        reason=error_type,
    )
    outcome = wait_retry_backoff(
        agent,
        wait_time,
        activity_label="primary transport recovery",
        honor_patched_sleep=True,
    )
    if outcome != "interrupted":
        emit_retry_starting_phase(agent)
