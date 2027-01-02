"""Connection admission latch (P3, default off): protects new connection attempts only.

Never wraps ordinary ``browser_exec`` page calls, so page errors/timeouts never latch a
browser endpoint into ``needs_attention``. Opt-in requires ``browser.workflow.mode:
visual`` AND ``browser.workflow.connection_guard: true``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home
from tools.browser_launcher_holders import records_lock
from tools.browser_use_flow_io import atomic_write_json, read_json

logger = logging.getLogger(__name__)

CONCURRENT_CONNECT_MSG = "Another task is already connecting to this browser; no new request was sent"


class ConnectionGuardRefused(RuntimeError):
    """Connection admission refused (concurrent attempt or latched needs_attention)."""


def connection_guard_enabled() -> bool:
    from tools import browser_session_cloud as bsc
    from tools.browser_use_flow_io import merge_workflow_cfg

    sec = bsc.browser_section()
    wf = merge_workflow_cfg(sec.get("workflow") if isinstance(sec, dict) else None)
    return wf.get("mode") == "visual" and bool(wf.get("connection_guard"))


def _guard_root(home: Any = None) -> Path:
    root_home = Path(home if home is not None else get_hermes_home())
    return root_home / "cache" / "browser" / "connect-guard"


def _entry_dir(endpoint: str, home: Any = None) -> Path:
    digest = hashlib.sha256(str(endpoint).encode("utf-8")).hexdigest()[:24]
    return _guard_root(home) / digest


def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(p, 0o700)
        except OSError:
            logger.debug("connect-guard chmod skipped", exc_info=True)


def _latch_needs_attention(entry_dir: Path, reason: str, home: Any = None, task_id: Any = None) -> None:
    from agent.redact import redact_sensitive_text
    doc = {
        "state": "needs_attention", "reason": redact_sensitive_text(str(reason), force=True)[:300],
        "at": time.time(), "endpoint": entry_dir.name,
    }
    if task_id:
        doc["task_id"] = str(task_id)
    atomic_write_json(Path(entry_dir) / "state.json", doc)


def _read_latched(entry_dir: Path) -> Optional[str]:
    """Returns reason string if latched/corrupt, else None."""
    sp = Path(entry_dir) / "state.json"
    if not sp.exists():
        return None
    data = read_json(sp, None)
    if not isinstance(data, dict) or "state" not in data:
        return "corrupt connection guard state file"
    if data.get("state") == "needs_attention":
        return str(data.get("reason") or "needs_attention")
    return None


class _Attempt:
    """Handle passed to `with connection_attempt(...) as att:` for non-raising failure results."""

    def __init__(self, entry_dir: Path, active: bool = True, task_id: Optional[str] = None):
        self._entry_dir = entry_dir
        self._active = active
        self.task_id = task_id
        self.failed = False

    def fail(self, reason: str) -> None:
        if not self._active:
            return
        self.failed = True
        _latch_needs_attention(self._entry_dir, reason, task_id=self.task_id)


@contextmanager
def connection_attempt(endpoint: str, *, enabled: Optional[bool] = None, home: Any = None,
                       task_id: Optional[str] = None):
    """One connection attempt per endpoint; latch needs_attention on failure/cancel/att.fail()."""
    on = connection_guard_enabled() if enabled is None else bool(enabled)
    if not on:
        yield _Attempt(Path(), active=False)
        return
    entry_dir = _entry_dir(str(endpoint), home)
    _ensure_dir(entry_dir)
    with records_lock(entry_dir, blocking=False) as held:
        if not held:
            raise ConnectionGuardRefused(CONCURRENT_CONNECT_MSG)
        latched = _read_latched(entry_dir)
        if latched is not None:
            if latched == "corrupt connection guard state file":
                _latch_needs_attention(entry_dir, latched, home, task_id=task_id)
            raise ConnectionGuardRefused(
                f"Browser connection guard is needs_attention ({latched[:160]}); run host /browser rearm first.")
        att = _Attempt(entry_dir, task_id=task_id)
        try:
            yield att
        except BaseException as exc:
            _latch_needs_attention(entry_dir, f"{type(exc).__name__}: {exc}", home, task_id=task_id)
            raise
        else:
            if not att.failed:
                doc = {"state": "ok", "at": time.time(), "endpoint": entry_dir.name}
                if task_id:
                    doc["task_id"] = str(task_id)
                atomic_write_json(entry_dir / "state.json", doc)


def rearm_connection(endpoint: Optional[str] = None, task_id: Optional[str] = None,
                     *, home: Any = None) -> dict:
    """Host-only rearm of latched endpoints (clears needs_attention after busy-lock check)."""
    if os.environ.get("BU_REARM_BLOCK") == "1":
        return {"ok": False, "messages": ["Connection guard rearm is disabled inside a browser_exec subprocess."], "rearmed": 0}
    base = _guard_root(home)
    dirs: list[Path] = []
    if endpoint:
        dirs = [_entry_dir(str(endpoint), home)]
    elif base.is_dir():
        try:
            dirs = [d for d in sorted(base.iterdir(), key=lambda p: p.name)[:200] if d.is_dir()]
        except OSError:
            dirs = []

    messages, rearmed = [], 0
    all_ok = True
    for d in dirs:
        if not (d / "state.json").exists():
            if endpoint:
                messages.append(f"No connection guard state recorded for this endpoint (id {d.name[:12]}).")
            continue
        with records_lock(d, blocking=False) as held:
            if not held:
                all_ok = False
                messages.append(f"Connection is still in progress for id {d.name[:12]}; try rearm after it finishes.")
                continue
            data = read_json(d / "state.json", {}) or {}
            if not endpoint and isinstance(data, dict):
                if task_id and str(data.get("task_id") or "") != str(task_id):
                    continue  # task_id-scoped rearm never touches other endpoints
                if not task_id and data.get("state") != "needs_attention":
                    continue  # bare rearm only clears latched needs_attention entries
            doc = {"state": "ok", "rearmed_at": time.time(), "endpoint": d.name}
            if isinstance(data, dict) and data.get("task_id"):
                doc["task_id"] = data["task_id"]
            atomic_write_json(d / "state.json", doc)
        rearmed += 1
        messages.append(f"Rearmed connection guard for id {d.name[:12]}.")
    if not messages:
        messages.append("No latched connection guard states found to rearm.")
    return {"ok": all_ok, "messages": messages, "rearmed": rearmed}
