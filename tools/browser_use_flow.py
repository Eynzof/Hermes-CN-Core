"""Visual flow state coordination, handoff/recovery transitions and file ledgers."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from tools.browser_use_flow_io import (
    append_readbacks,
    atomic_write_json,
    flow_dir_for,
    load_flow,
    merge_workflow_cfg,
    read_json,
    save_flow,
)
from tools.browser_use_flow_readback import (
    apply_readback_to_flow,
    readback_key,
    readback_reminder,
    record_goal_for_batch,
    required_readback_list,
)
from tools.browser_use_flow_receipt import redact_text, redact_url

logger = logging.getLogger(__name__)

HANDOFF_RECEIPT_NOTE = (
    "Save handoff recorded; end browser work now and report the handoff receipt for verification; "
    "do not reopen the draft"
)


def prior_frame_for_readback(flow: dict) -> Optional[dict]:
    f = flow.get("frame")
    if not isinstance(f, dict) or not f.get("sha256"):
        return None
    path = f.get("path") or ""
    if not path or not Path(path).is_file():
        return None
    if flow.get("last_url") != f.get("url"):
        return None
    return f


def apply_and_record_readback(flow_dir: Any, flow: dict, values: dict, frame: dict) -> tuple[bool, list[str]]:
    changed, ack = apply_readback_to_flow(flow, values)
    entry = {
        "frame_sha256": frame.get("sha256"),
        "frame_url": frame.get("url"),
        "goals": ack,
        "values": dict(values),
        "at": time.time(),
    }
    append_readbacks(flow_dir, [entry])
    return changed, ack


def normalized_origin(url: str) -> tuple[str, str, Optional[int]]:
    parts = urlsplit(url or "")
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


def confirm_save_handoff(*, save: bool, runtime_visual: bool, status: str, exit_code: int,
                         report_complete: bool, before_url: str, after_url: str,
                         screenshot_reused: bool, frame_path: str, frame_error: Any,
                         pending_dialogs: list) -> bool:
    """Only a successful requested save batch with a fresh same-origin URL transition."""
    if not (save and runtime_visual and status == "completed" and exit_code == 0):
        return False
    if not report_complete or screenshot_reused or frame_error:
        return False
    if not before_url or not after_url or before_url == after_url:
        return False
    if not frame_path or not Path(frame_path).is_file():
        return False
    if pending_dialogs:
        return False
    return normalized_origin(before_url) == normalized_origin(after_url)


def write_handoff(flow_dir: Any, flow: dict, before_url: str, after_url: str, frame_path: str, sha256: str) -> dict:
    b_red, a_red = redact_url(before_url), redact_url(after_url)
    evidence = {
        "reason": "save_transition", "before_url": b_red, "after_url": a_red,
        "frame_path": str(frame_path), "sha256": sha256, "at": time.time(),
    }
    atomic_write_json(Path(flow_dir) / "handoff.json", evidence)
    verification = {
        "mode": "browser_visual", "status": "pending",
        "evidence": {"before_url": b_red, "after_url": a_red, "frame_path": str(frame_path), "sha256": sha256},
    }
    atomic_write_json(Path(flow_dir) / "verification.json", verification)
    flow["handoff"] = evidence
    flow["frozen"] = True
    flow["freeze_reason"] = "handoff"
    return {"before_url": b_red, "after_url": a_red, "verification": "pending"}


def mark_recovery(flow_dir: Any, flow: dict, reason: str, upload_manager: Any = None) -> None:
    rec = {"state": "read_only", "reason": redact_text(reason)[:500], "at": time.time()}
    atomic_write_json(Path(flow_dir) / "recovery.json", rec)
    flow["recovery"] = rec
    flow["frozen"] = True
    flow["recovery_reason"] = rec["reason"]
    if flow.get("freeze_reason") != "handoff":
        flow["freeze_reason"] = "recovery"
    settle_inflight_uploads(flow_dir, manager=upload_manager)


def recovery_is_read_only(flow_dir: Any, flow: Optional[dict] = None) -> bool:
    if flow and isinstance(flow.get("recovery"), dict) and flow["recovery"].get("state") == "read_only":
        return True
    rec = read_json(Path(flow_dir) / "recovery.json", None)
    return bool(isinstance(rec, dict) and rec.get("state") == "read_only")


def settle_inflight_uploads(flow_dir: Any, manager: Any = None) -> None:
    if manager is not None and hasattr(manager, "settle_all"):
        try:
            manager.settle_all()
            return
        except (OSError, ValueError):
            logger.debug("upload manager settle_all failed; falling back to file settle", exc_info=True)
    path = Path(flow_dir) / "uploads.json"
    if not path.exists():
        return
    data = read_json(path, None)
    if not isinstance(data, dict):
        return
    changed = False
    for work_id, mapping in list(data.items()):
        if not isinstance(mapping, dict):
            continue
        for p, state in list(mapping.items()):
            if state == "in_flight":
                mapping[p] = "unknown"
                changed = True
    if changed:
        atomic_write_json(path, data)


def focused_supervisor_for_task(task_id: Optional[str]):
    """Return task supervisor, ensuring its page session/bridge follows the driven tab browser_exec uses."""
    from tools import browser_supervisor as bsup
    sup = bsup.SUPERVISOR_REGISTRY.get(task_id or "default")
    if sup is None:
        return None
    driven = getattr(sup, "_driven_target_id", None)
    if driven and driven != getattr(sup, "_hermes_dialog_focused_tid", None):
        try:
            res = sup.focus_page("", timeout=5.0)
            if isinstance(res, dict) and res.get("ok"):
                sup._hermes_dialog_focused_tid = driven
        except (AttributeError, RuntimeError, OSError, TypeError, ValueError):
            logger.debug("supervisor focus on driven tab failed", exc_info=True)
    return sup


def pending_dialogs_for_task(task_id: Optional[str]) -> list[dict]:
    try:
        sup = focused_supervisor_for_task(task_id)
        if sup is None:
            return []
        snap = sup.snapshot()
        out = []
        for d in getattr(snap, "pending_dialogs", ()) or ():
            item = d.to_dict() if hasattr(d, "to_dict") else dict(d)
            out.append(item if isinstance(item, dict) else {})
        return out
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("pending dialog snapshot failed", exc_info=True)
        return []


def write_progress_json(flow_dir: Any, flow: dict) -> dict:
    reminder = readback_reminder(flow)
    rb_list = read_json(Path(flow_dir) / "readbacks.json", [])
    doc = {
        "todo": flow.get("todo") or "",
        **reminder,
        "readbacks_count": len(rb_list) if isinstance(rb_list, list) else 0,
        "saved_at": time.time(),
    }
    atomic_write_json(Path(flow_dir) / "progress.json", doc)
    return reminder


def update_metrics(flow_dir: Any, flow: dict, updates: dict, status: str) -> None:
    m = flow.setdefault("metrics", {})
    for k, v in (updates or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            m[k] = m.get(k, 0) + v
    sc = dict(m.get("status_counts") or {})
    sc[status] = sc.get(status, 0) + 1
    m["status_counts"] = sc
    atomic_write_json(Path(flow_dir) / "metrics.json",
                      {"totals": m, "status_counts": sc, "updated_at": time.time()})


def compact_public_flow_frame(frame: Optional[dict]) -> Optional[dict]:
    if not isinstance(frame, dict):
        return None
    return {k: v for k, v in frame.items() if v is not None}
