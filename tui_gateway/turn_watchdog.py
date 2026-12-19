"""[CN-fork] P-041: end a Desktop/TUI turn that has shown no agent activity for too long.

The v0.23.6 sync dropped the fork's turn watchdog (cn.27 ``tui_gateway/server.py::_start_turn_watchdog``),
so a turn stuck on a dead provider stream or a wedged tool kept the session "running" forever. This is
the same watchdog on the v1.0 layout, with two differences:

* The clock is the agent's own activity (``get_activity_summary()["seconds_since_activity"]``, host
  sleep removed), as in upstream's ``gateway.run._watch_gateway_turn_inactivity``. cn.27 counted the
  frames the gateway emitted, but v1.0's usage ticker emits on a timer, so that clock never goes stale.
* An open server→client request that waits on a person (clarify, approval, sudo, secret, ...) pauses
  it, and the turn gets a full window again once the request is answered, cancelled or expires. Window
  reads the renderer answers by itself do not pause it.

``gateway.turn_watchdog_seconds`` sets the window (default 600); ``0`` or a negative value turns it off.
On firing it stores the failure (P-100, code ``turn_timeout``), emits ``error``, releases the session
and interrupts the agent.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from agent.memory_provider import ctx_bound
from agent.session_activity import AwakeIdleMeter

logger = logging.getLogger(__name__)

DEFAULT_SECONDS = 600
POLL_SECONDS = 10.0
# Requests the renderer answers without a person (window-owned bridges): they never pause the watchdog.
_AUTOMATIC_REQUESTS = frozenset({"preview.read", "preview.act", "terminal.read", "window.read"})


def configured_seconds(cfg: Any) -> float:
    """``gateway.turn_watchdog_seconds``: a positive number, ``0`` (off) for zero or less, else the default."""
    gateway = cfg.get("gateway") if isinstance(cfg, dict) else None
    value = gateway.get("turn_watchdog_seconds") if isinstance(gateway, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_SECONDS
    return float(value) if value > 0 else 0.0


def waiting_on_person(sid: str) -> bool:
    """True while *sid* has an open server→client request that a person has to answer."""
    from tui_gateway import server_requests

    try:
        methods = {req.get("method") for req in server_requests.open_requests(sid)}
        methods.add(server_requests.pending_kind(sid))  # the oldest one, replayable or not
    except Exception:  # health: allow BLE001 -- a broken registry read must not end a live turn; logged
        logger.debug("turn watchdog: reading open requests for %s failed", sid, exc_info=True)
        return False
    return any(m and m not in _AUTOMATIC_REQUESTS for m in methods)


def _reported_idle(agent: Any) -> float | None:
    try:
        idle = agent.get_activity_summary().get("seconds_since_activity")
        return None if idle is None else max(0.0, float(idle))
    except Exception:  # health: allow BLE001 -- as upstream's gateway watchdog: fall back to elapsed time; logged
        logger.debug("turn watchdog: activity summary unavailable", exc_info=True)
        return None


def _fire(sid: str, session: dict, threshold: float) -> None:
    from tui_gateway import server

    logger.warning("Turn watchdog fired for session %s after %ss of inactivity", sid, threshold)
    message = (f"Turn timed out after {threshold:g}s of inactivity. "
               "The agent may be stuck waiting for a provider or tool.")
    # session_history's helpers are bound onto ``server`` at import (bind_module), which ty cannot see.
    try:  # P-100: the turn thread may never return, so the failure is stored here
        server._record_turn_outcome(  # ty: ignore[unresolved-attribute]
            session, sid=sid, status="error", error=message, display_text=message,
            error_surface={"layer": "gateway", "code": "turn_timeout", "retryable": True})
    except Exception:
        logger.debug("turn watchdog: recording the outcome failed", exc_info=True)
    try:
        server._emit("error", sid, {"message": message})
    except Exception:
        logger.debug("turn watchdog: emitting the error failed", exc_info=True)
    try:
        with session.get("history_lock") or threading.RLock():
            server._clear_inflight_turn(session)  # ty: ignore[unresolved-attribute]
            session["running"] = False
    except Exception:
        logger.debug("turn watchdog: releasing the session failed", exc_info=True)
    agent = session.get("agent")
    if agent is not None and callable(getattr(agent, "interrupt", None)):
        try:
            agent.interrupt("Turn watchdog: no activity")
        except Exception:
            logger.debug("turn watchdog: interrupting the agent failed", exc_info=True)


def start(sid: str, session: dict, *, threshold: float | None = None,
          poll_seconds: float = POLL_SECONDS) -> Callable[[], None]:
    """Watch the running turn of *sid*; returns the stop function the turn calls when it ends."""
    from tui_gateway import server

    if threshold is None:
        threshold = configured_seconds(server._load_cfg())
    if threshold <= 0:
        return lambda: None
    stop = threading.Event()

    def watch() -> None:
        origin, awake, waiting = time.monotonic(), AwakeIdleMeter(), False
        while not stop.wait(poll_seconds):
            if not session.get("running"):
                return
            if waiting_on_person(sid):
                waiting = True
                continue
            now = time.monotonic()
            if waiting:  # answered, cancelled or expired: the resumed turn gets a full window
                origin, awake, waiting = now, AwakeIdleMeter(), False
                continue
            idle = now - origin
            reported = _reported_idle(session.get("agent"))
            if reported is not None:
                idle = min(idle, awake.measure(reported))
                origin = now - idle
            if idle >= threshold and not stop.is_set():
                _fire(sid, session, threshold)
                return

    # server's import-time Thread, as the usage ticker: tests swap threading.Thread for an inline stub,
    # and inline this loop would hold the turn until the threshold. ctx_bound keeps the contextvars.
    server._RealThread(target=ctx_bound(watch), name=f"turn-watchdog-{sid}", daemon=True).start()
    return stop.set
