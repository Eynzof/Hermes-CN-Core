"""Host-only recovery/rearm functions for visual browser flows (never model tools).

Called from ``browser.manage`` JSON-RPC and local ``/browser`` slash handlers.
Every mutation takes the same non-blocking cross-process ``<flow_dir>`` busy lock as
``browser_exec`` so an in-flight batch is never unfrozen underneath itself.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_constants import get_hermes_home
from tools.browser_launcher_holders import records_lock
from tools.browser_use_flow import (
    recovery_is_read_only,
    settle_inflight_uploads,
    write_progress_json,
)
from tools.browser_use_flow_io import atomic_write_json, flow_dir_for, load_flow, read_json, save_flow

logger = logging.getLogger(__name__)

MAX_SCAN_FLOWS = 500
NO_FROZEN_MSG = "No frozen browser workflow found for this session."
BUSY_MSG = "A browser batch is still running; wait for it to finish or time out before reconciling"


def _rearm_blocked() -> bool:
    return os.environ.get("BU_REARM_BLOCK") == "1"


def _flow_root(owning_home: Any) -> Path:
    root_home = Path(owning_home if owning_home is not None else get_hermes_home())
    return root_home / "cache" / "browser-use" / "flows"


def _scan_flows(owning_home: Any, *, session_id: Optional[str], task_id: Optional[str],
                session: Optional[str]) -> list[tuple[Path, dict]]:
    root = _flow_root(owning_home)
    if not root.is_dir():
        return []
    try:
        paths = sorted(root.glob("*/flow.json"), key=_safe_mtime, reverse=True)[:MAX_SCAN_FLOWS]
    except OSError:
        return []

    out = []
    seen_dirs = set()
    for p in paths:
        fd = p.parent
        flow = load_flow(fd)
        key = flow.get("key") or {}
        if session_id is not None and str(key.get("session_id") or "") != str(session_id or ""):
            continue
        if task_id is not None and str(key.get("task_id") or "default") != str(task_id or "default"):
            continue
        if session is not None and str(key.get("session") or "") != str(session or ""):
            continue
        out.append((fd, flow))
        seen_dirs.add(str(fd))

    # Explicit key triple hashes directly to its flow dir even if flow.json was not written yet.
    if task_id is not None:
        exact_fd = flow_dir_for(session_id=session_id, task_id=task_id, session=session, home=owning_home, create=False)
        if str(exact_fd) not in seen_dirs and exact_fd.is_dir() and (
                (exact_fd / "uploads.json").exists() or (exact_fd / "uploads_needs_attention.json").exists()):
            flow = load_flow(exact_fd)
            flow["key"] = {"session_id": session_id or "", "task_id": task_id or "default", "session": session or ""}
            out.append((exact_fd, flow))
    return out


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _label(fd: Path, flow: dict) -> str:
    key = flow.get("key") or {}
    tid = str(key.get("task_id") or "default")[:8]
    sess = str(key.get("session") or "-")
    reason = str(flow.get("freeze_reason") or (flow.get("recovery") or {}).get("state") or "frozen")
    return f"task={tid} session={sess} reason={reason} id={fd.name[:12]}"


def _select_targets(*, owning_home: Any, session_id: Optional[str], task_id: Optional[str],
                    session: Optional[str], all_matching: bool,
                    predicate: Callable[[Path, dict], bool]) -> dict:
    matched = [(fd, f) for fd, f in _scan_flows(
        owning_home, session_id=session_id, task_id=task_id, session=session) if predicate(fd, f)]
    labels = [_label(fd, f) for fd, f in matched]
    if not matched:
        return {"selected": [], "result": {"ok": False, "messages": [NO_FROZEN_MSG], "candidates": []}}
    if len(matched) == 1 or all_matching or task_id is not None:
        return {"selected": matched, "result": None}
    msg = "Multiple frozen browser workflows match; pass --task-id, --session or --all to disambiguate."
    return {
        "selected": [],
        "result": {"ok": False, "messages": [msg, *labels], "candidates": labels},
    }


def _mutate_locked(fd: Path, action: str, mutate: Callable[[dict], str], extra_history: dict,
                   key_hint: Optional[dict] = None) -> tuple[bool, str]:
    with records_lock(Path(fd), blocking=False) as held:
        if not held:
            return False, f"{BUSY_MSG} (flow {Path(fd).name[:12]})."
        flow = load_flow(fd)
        if not flow.get("key") and key_hint:
            flow["key"] = dict(key_hint)
        msg = mutate(flow)
        hist = list(flow.get("rearm_history") or [])
        flow["rearm_history"] = (hist + [{"action": action, "at": time.time(), **extra_history}])[-50:]
        save_flow(fd, flow)
        write_progress_json(fd, flow)
        return True, msg


def resume_handoff(owning_home: Any = None, session_id: Optional[str] = None,
                   task_id: Optional[str] = None, session: Optional[str] = None,
                   all_matching: bool = False) -> dict:
    """Clear ONLY handoff freezes; never touch recovery read_only freezes or upload ledgers."""
    if _rearm_blocked():
        return {"ok": False, "messages": ["Browser resume is disabled inside a browser_exec subprocess."], "resumed": 0}
    pick = _select_targets(
        owning_home=owning_home, session_id=session_id, task_id=task_id, session=session,
        all_matching=all_matching,
        predicate=lambda fd, f: bool(f.get("frozen")) and f.get("freeze_reason") == "handoff")
    if pick["result"] is not None:
        return {**pick["result"], "resumed": 0}

    def apply_resume(flow: dict) -> str:
        flow["save_requested"] = False
        if recovery_is_read_only(current_fd, flow):
            flow["frozen"] = True
            flow["freeze_reason"] = "recovery"
            return "Handoff flag cleared; recovery read-only freeze remains active."
        flow["frozen"] = False
        flow["freeze_reason"] = ""
        return "Resumed handoff-frozen browser workflow."

    messages, ok_count = [], 0
    for current_fd, _flow in pick["selected"]:
        ok, msg = _mutate_locked(current_fd, "resume", apply_resume, {}, key_hint=_flow.get("key"))
        ok_count += 1 if ok else 0
        messages.append(f"{msg} ({_label(current_fd, _flow)})" if ok else msg)
    return {"ok": ok_count == len(pick["selected"]), "messages": messages, "resumed": ok_count,
            "candidates": []}


def _clear_unknown_work(fd: Path, work_id: str) -> int:
    settle_inflight_uploads(fd)
    path = Path(fd) / "uploads.json"
    data = read_json(path, None)
    removed = 0
    if isinstance(data, dict) and isinstance(data.get(work_id), dict):
        mapping = data[work_id]
        for p_key in list(mapping):
            if mapping[p_key] == "unknown":
                mapping.pop(p_key, None)
                removed += 1
        atomic_write_json(path, data)
    marker = Path(fd) / "uploads_needs_attention.json"
    if marker.exists():
        try:
            marker.unlink()
        except OSError:
            logger.debug("uploads marker unlink failed", exc_info=True)
    return removed


def reconcile_recovery(owning_home: Any = None, session_id: Optional[str] = None,
                       task_id: Optional[str] = None, session: Optional[str] = None,
                       clear_upload_work: Optional[str] = None,
                       all_matching: bool = False) -> dict:
    """Resolve recovery read_only freezes; keep uploads.json unknown unless work_id explicit."""
    if _rearm_blocked():
        return {"ok": False, "messages": ["Browser reconcile is disabled inside a browser_exec subprocess."], "resolved": 0}
    has_wid = isinstance(clear_upload_work, str) and bool(clear_upload_work.strip())

    def predicate(fd: Path, f: dict) -> bool:
        if recovery_is_read_only(fd, f) or f.get("freeze_reason") == "recovery":
            return True
        if (fd / "uploads_needs_attention.json").exists():
            return True  # corrupt-ledger needs_attention marker cleared by explicit host reconcile
        if has_wid and task_id is not None:
            return True
        if has_wid and _flow_has_upload_work(fd, clear_upload_work):
            return True
        return False

    pick = _select_targets(
        owning_home=owning_home, session_id=session_id, task_id=task_id, session=session,
        all_matching=all_matching, predicate=predicate)
    if pick["result"] is not None:
        return {**pick["result"], "resolved": 0}

    def apply_reconcile(flow: dict) -> str:
        settle_inflight_uploads(current_fd)
        _archive_recovery_file(current_fd, flow)
        if flow.get("freeze_reason") != "handoff":
            flow["frozen"] = False
            flow["freeze_reason"] = ""
        flow["recovery"] = {"state": "resolved", "at": time.time()}
        flow.pop("recovery_reason", None)
        marker = current_fd / "uploads_needs_attention.json"
        if marker.exists() and not has_wid:
            try:
                marker.unlink()
            except OSError:
                logger.debug("uploads marker unlink failed during reconcile", exc_info=True)
        cleared = _clear_unknown_work(current_fd, clear_upload_work) if has_wid else 0
        base = "Reconciled browser recovery state (recovery.json resolved)."
        if has_wid:
            return f"{base} Cleared {cleared} unknown upload entries for work_id {clear_upload_work}; other work_ids unchanged."
        return f"{base} uploads.json unknown entries (if any) were kept; pass --work-id to clear a verified item."

    messages, ok_count = [], 0
    for current_fd, _flow in pick["selected"]:
        ok, msg = _mutate_locked(current_fd, "reconcile", apply_reconcile,
                                 {"clear_upload_work": clear_upload_work if has_wid else None},
                                 key_hint=_flow.get("key"))
        ok_count += 1 if ok else 0
        messages.append(f"{msg} ({_label(current_fd, _flow)})" if ok else msg)
    return {"ok": ok_count == len(pick["selected"]), "messages": messages,
            "resolved": ok_count, "candidates": []}


def _flow_has_upload_work(fd: Path, work_id: str) -> bool:
    data = read_json(Path(fd) / "uploads.json", None)
    return isinstance(data, dict) and work_id in data and isinstance(data[work_id], dict)


def _archive_recovery_file(fd: Path, flow: dict) -> None:
    path = Path(fd) / "recovery.json"
    prior = read_json(path, None)
    hist = []
    now = time.time()
    if isinstance(prior, dict):
        hist = list(prior.get("history") or [])
        hist.append({
            "state": prior.get("state"), "reason": prior.get("reason"),
            "at": prior.get("at"), "resolved_at": now,
        })
    else:
        prev_flow_rec = flow.get("recovery") or {}
        hist.append({"state": prev_flow_rec.get("state"), "reason": prev_flow_rec.get("reason"), "resolved_at": now})
    atomic_write_json(path, {
        "state": "resolved", "at": now, "resolved_at": now, "history": hist[-30:],
    })
