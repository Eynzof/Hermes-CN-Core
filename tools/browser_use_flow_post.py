"""Host post-processing after a visual child batch exits (or times out)."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from agent.redact import redact_sensitive_text
from tools import browser_use_view as view
from tools.browser_use_contract import ContractError, help_text
from tools.browser_use_flow import (
    HANDOFF_RECEIPT_NOTE,
    apply_and_record_readback,
    confirm_save_handoff,
    mark_recovery,
    pending_dialogs_for_task,
    settle_inflight_uploads,
    update_metrics,
    write_handoff,
    write_progress_json,
)
from tools.browser_use_flow_budget import closeout_budget, code_digest, record_progress
from tools.browser_use_flow_io import atomic_write_json, read_json, save_flow
from tools.browser_use_flow_readback import readback_reminder, record_goal_for_batch
from tools.browser_use_flow_receipt import (
    build_receipt,
    image_receipt_field,
    make_multimodal_result,
    redact_text,
    redact_url,
)
from tools.registry import tool_result

logger = logging.getLogger(__name__)

_STDOUT_HEAD = 2048
_STDOUT_TAIL = 6144
_STDERR_CAP = 4000
_FAILURE_STATUSES = ("stopped", "rejected", "timeout", "blocked")


def truncate_stdout(text: str, log_path: Any) -> str:
    if len(text or "") <= _STDOUT_HEAD + _STDOUT_TAIL:
        return text or ""
    omitted = len(text) - _STDOUT_HEAD - _STDOUT_TAIL
    return f"{text[:_STDOUT_HEAD]}\n… [stdout truncated: {omitted} chars omitted, {len(text)} chars total, full log in {log_path}] …\n{text[-_STDOUT_TAIL:]}"


def load_batch_report(page_cfg: dict) -> tuple[dict, bool]:
    final_p = Path(page_cfg["batch_json_path"])
    if final_p.is_file():
        data = read_json(final_p, None)
        if isinstance(data, dict) and data.get("report_complete"):
            return data, True
    partial = read_json(page_cfg["batch_partial_json_path"], None)
    if isinstance(partial, dict):
        return partial, False
    if isinstance(read_json(final_p, None), dict):
        return read_json(final_p, {}), False
    return {}, False


def _unfinished_dispatches(report: dict) -> bool:
    return any(isinstance(r, dict) and r.get("ok") is not True for r in (report.get("dispatch_records") or []))


def classify_batch(report: dict, report_complete: bool, proc_rc: int, timed_out: bool) -> dict:
    commands = int(report.get("commands") or 0)
    unfinished = _unfinished_dispatches(report)
    err_code = report.get("error_code")
    msg = report.get("error") or ""

    if timed_out or report.get("deadline") or proc_rc == 124:
        return {"status": "timeout", "effect": "unknown", "error_code": err_code or "timeout",
                "message": msg, "uncertain": True, "commands": commands}
    refused_code = report.get("uncaught_refused")
    if refused_code:
        return {"status": "rejected" if commands == 0 else "stopped", "effect": "unknown" if unfinished else "none",
                "error_code": refused_code, "message": msg, "uncertain": unfinished, "commands": commands}
    if report.get("checkpoint") and report_complete and proc_rc == 0:
        return {"status": "checkpoint", "effect": None, "error_code": None,
                "message": "", "uncertain": False, "commands": commands}
    if report_complete and proc_rc == 0:
        return {"status": "completed", "effect": None, "error_code": err_code if err_code == "host_policy_refused" else None,
                "message": "", "uncertain": False, "commands": commands}
    # Failed or incomplete batch: effect decided by dispatch_records pairing, never by NameError alone.
    eff = "unknown" if unfinished else "none"
    default_code = "incomplete_report" if not report_complete else (err_code or "program_error")
    return {"status": "stopped", "effect": eff, "error_code": err_code or default_code,
            "message": msg, "uncertain": unfinished, "commands": commands}


def _save_batch_log(flow_dir: Path, bnum: int, stdout_raw: str) -> Path:
    log_path = flow_dir / "logs" / f"batch-{bnum:04d}.out"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(stdout_raw or "", encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            logger.debug("stdout log chmod skipped", exc_info=True)
    return log_path


def _frame_and_pixels(job: dict, flow: dict, cfg: dict, report: dict, prev_frame: Optional[dict]) -> dict:
    runtime_visual = bool(job["runtime_visual"])
    out = {
        "new_frame": None, "display_frame": prev_frame, "screenshot_reused": False,
        "screenshot_unchanged": False, "image_changed": False, "url_changed": False,
        "effect_info": {}, "frame_error": report.get("frame_error"),
    }
    rep_frame = report.get("frame")
    has_new = (runtime_visual and report.get("frame_captured") and isinstance(rep_frame, dict)
               and rep_frame.get("path") and Path(rep_frame["path"]).is_file())
    if has_new:
        try:
            from tools.vision_tools_history_budget import resolve_embed_target_bytes
            nf = view.prepare_model_frame(
                flow_dir=job["flow_dir"], orig_path=rep_frame["path"], meta=rep_frame,
                image_edge=int(cfg.get("image_edge") or 1024), target_bytes=resolve_embed_target_bytes(),
                frame_seq=int(job["page_cfg"]["frame_seq"]), meta_path=job["page_cfg"].get("frame_meta_path"))
            out["new_frame"] = nf
            out["display_frame"] = nf
            if prev_frame and prev_frame.get("path") and Path(prev_frame["path"]).is_file():
                eff_info, changed = view.pixel_diff(Path(prev_frame["path"]).read_bytes(), Path(nf["path"]).read_bytes())
                out["effect_info"] = eff_info
                out["image_changed"] = changed
                out["screenshot_unchanged"] = not changed
                out["url_changed"] = (prev_frame.get("url") != nf.get("url"))
            flow["frame"] = nf
            flow["last_url"] = nf.get("url") or flow.get("last_url") or ""
            flow["viewport"] = {
                "css_width": nf.get("css_width"), "css_height": nf.get("css_height"),
                "dpr": nf.get("dpr", 1), "pinned": bool(nf.get("pinned", False)),
            }
            return out
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("model frame post-processing failed: %s", exc, exc_info=True)
            out["frame_error"] = f"frame post-processing failed: {type(exc).__name__}"

    # Reuse existing prior frame path when available (or fall back to child-reported auxiliary path only if none).
    if prev_frame and prev_frame.get("path") and Path(prev_frame["path"]).is_file():
        out["screenshot_reused"] = True
        out["screenshot_unchanged"] = bool(runtime_visual and not out["frame_error"])
        flow["viewport"] = flow.get("viewport") or {
            "css_width": prev_frame.get("css_width"), "css_height": prev_frame.get("css_height"),
            "dpr": prev_frame.get("dpr", 1), "pinned": False,
        }
    rep_url = report.get("last_url") or (prev_frame or {}).get("url") or flow.get("last_url") or ""
    if rep_url:
        flow["last_url"] = rep_url
    return out


def _apply_child_readbacks_and_todo(job: dict, flow: dict, report: dict, pre_frame: Optional[dict]) -> tuple[bool, list]:
    changed_any = bool(job.get("readback_changed_pre"))
    rejected = []
    accepted_list = report.get("readback_accepted") or []
    for vals in accepted_list:
        if not pre_frame:
            rejected.append("no_prior_frame")
            continue
        try:
            ch, _ack = apply_and_record_readback(job["flow_dir"], flow, vals, pre_frame)
            changed_any = changed_any or ch
        except ContractError as exc:
            rejected.append(exc.message[:80])
    todo_req = report.get("todo_request")
    if isinstance(todo_req, str):
        flow["todo"] = todo_req
    return changed_any, rejected


def _refresh_upload_guard_pixel(flow_dir: Path, flow: dict) -> None:
    """Keep single_input pixel baseline current after the upload's own observed frame."""
    ug_path = flow_dir / "upload_guard.json"
    if not ug_path.exists():
        return
    from urllib.parse import urlsplit
    ug = read_json(ug_path, None)
    if not isinstance(ug, dict) or not isinstance(ug.get("single_input"), dict):
        return
    stored = ug["single_input"]
    url = flow.get("last_url") or ""
    parts = urlsplit(url)
    url_key = f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.scheme else url
    cur_pix = (flow.get("frame") or {}).get("pixel_sha256")
    if stored.get("url_key") == url_key and cur_pix and stored.get("pixel_sha256") != cur_pix:
        stored["pixel_sha256"] = cur_pix
        atomic_write_json(ug_path, ug)


def post_process_batch(job: dict) -> dict:
    flow_dir: Path = job["flow_dir"]
    flow = job["flow"]
    cfg = job["cfg"]
    page_cfg = job["page_cfg"]
    report, report_complete = load_batch_report(page_cfg)
    proc = job.get("proc")
    proc_rc = int(proc.returncode) if proc is not None else (124 if job.get("timed_out") else 1)
    stdout_raw = (proc.stdout if proc is not None and proc.stdout else "") or ""
    timed_out = bool(job.get("timed_out"))
    cls = classify_batch(report, report_complete, proc_rc, timed_out)
    status, effect_kind = cls["status"], cls["effect"]
    commands = cls["commands"]

    bnum = int(page_cfg["frame_seq"])
    log_path = _save_batch_log(flow_dir, bnum, stdout_raw)
    prev_frame = job.get("pre_frame")
    if status in ("timeout",) or cls["uncertain"]:
        reason = f"{status}: " + (cls["message"] or cls["error_code"] or "unconfirmed batch outcome")
        mark_recovery(flow_dir, flow, reason)
    else:
        settle_inflight_uploads(flow_dir)

    pix = _frame_and_pixels(job, flow, cfg, report, prev_frame)
    _refresh_upload_guard_pixel(flow_dir, flow)
    new_frame, display_frame = pix["new_frame"], pix["display_frame"]
    screenshot_reused = pix["screenshot_reused"]

    pending_dialogs = pending_dialogs_for_task(job.get("task_id")) if job.get("runtime_visual") else []
    current_dialog_ids = [str(d.get("id") or "") for d in pending_dialogs]
    dialog_changed = current_dialog_ids != list(flow.get("last_dialog_ids") or [])
    flow["last_dialog_ids"] = current_dialog_ids

    rb_changed, _rb_rejected = _apply_child_readbacks_and_todo(job, flow, report, prev_frame)
    record_goal_for_batch(flow, goal=job.get("goal"), report=report, status=status)

    code_hash = code_digest(job["model_code"])
    before_pix = (prev_frame or {}).get("pixel_sha256")
    flow["recent_pairs"] = (list(flow.get("recent_pairs") or []) + [[code_hash, before_pix]])[-8:]
    flow["last_code_hash"] = code_hash

    image_changed = bool(pix["image_changed"])
    url_changed = bool(pix["url_changed"])
    actions = report.get("actions") or {}
    non_temp_edit = bool(report.get("typed")) or bool({"upload", "drag"} & set(actions))
    succeeded = status in ("completed", "checkpoint")
    progress = record_progress(
        flow, code_hash=code_hash, commands=commands, actions=actions,
        image_changed=(image_changed or (new_frame is not None and prev_frame is None)),
        url_changed=url_changed, dialog_changed=dialog_changed,
        viewport_changed=bool(pix["effect_info"].get("viewport_changed")),
        pixel_sha256=(flow.get("frame") or {}).get("pixel_sha256"), non_temp_edit=non_temp_edit,
        save=bool(job.get("save")), succeeded=succeeded, readback_changed=rb_changed)

    limit = max(0, int(cfg.get("max_requests") or 0))
    used_now = int(flow.get("counters", {}).get("batches_used") or 0)
    budget = closeout_budget(limit, used_now, bool(flow.get("save_requested")))

    handoff_pub = None
    if confirm_save_handoff(
        save=bool(job.get("save")), runtime_visual=bool(job.get("runtime_visual")),
        status=status, exit_code=proc_rc, report_complete=report_complete,
        before_url=job.get("pre_url") or "", after_url=(new_frame or {}).get("url") or "",
        screenshot_reused=screenshot_reused, frame_path=(new_frame or {}).get("path") or "",
        frame_error=pix["frame_error"], pending_dialogs=pending_dialogs):
        status = "completed"
        handoff_pub = write_handoff(flow_dir, flow, job["pre_url"], new_frame["url"],
                                    new_frame["path"], new_frame.get("sha256") or "")

    reminder = write_progress_json(flow_dir, flow)
    flow["last_receipt_status"] = status

    receipt = _build_batch_receipt(
        job, flow, cfg, report, cls, status, effect_kind, commands, actions,
        display_frame, screenshot_reused, pix["screenshot_unchanged"], pix["effect_info"],
        progress, budget, handoff_pub, reminder, pending_dialogs, report_complete)

    if job.get("save") and not job["runtime_visual"]:
        receipt["save_note"] = "handoff unavailable without runtime visual frame; save flag recorded only"

    msg_for_model = redact_text(cls["message"]) if status in _FAILURE_STATUSES else ""
    if status == "timeout" and not msg_for_model:
        msg_for_model = (
            f"Browser batch timed out (outer timeout {page_cfg.get('outer_remaining_s')}s, "
            f"internal deadline {page_cfg.get('deadline_s')}s). The browser daemon may still be working; "
            "do not replay uncertain actions; run host reconcile before further input.")
    if handoff_pub:
        msg_for_model = HANDOFF_RECEIPT_NOTE
    if bool(cfg.get("require_final_result")) and status in ("completed", "checkpoint"):
        receipt["final_result_hint"] = (
            "When browser work is done, report completion on browser_exec with code='' and "
            "final_result={'status': 'completed'|'partial'|'blocked'}.")
    if msg_for_model:
        receipt["message"] = msg_for_model

    metric_deltas = _metric_deltas(report, pix, progress, budget, status, cls)
    update_metrics(flow_dir, flow, metric_deltas, status)

    outer = _outer_result(job, proc, proc_rc, stdout_raw, log_path, display_frame, receipt)
    mime = (display_frame or {}).get("mime") or "image/png"
    first_image = not flow.get("last_attached_pixel_sha")
    want_image = (
        job["runtime_visual"] and display_frame and pix.get("new_frame") is not None
        and (not pix["screenshot_unchanged"] or url_changed or first_image or handoff_pub
             or bool(cfg.get("attach_unchanged_image")))
    )
    if want_image:
        flow["last_attached_pixel_sha"] = display_frame.get("pixel_sha256") or ""
    save_flow(flow_dir, flow)
    if want_image:
        model_bytes = view.cached_model_bytes(display_frame.get("model_sha256") or "")
        if model_bytes:
            return make_multimodal_result(
                outer, model_bytes, mime, model_sha256=display_frame["model_sha256"],
                pixel_sha256=display_frame.get("pixel_sha256") or "",
                screenshot_path=display_frame["path"])
    return tool_result(outer)


def _build_batch_receipt(job, flow, cfg, report, cls, status, effect_kind, commands, actions,
                         display_frame, screenshot_reused, screenshot_unchanged, effect_info,
                         progress, budget, handoff_pub, reminder, pending_dialogs, report_complete) -> dict:
    runtime_visual = bool(job["runtime_visual"])
    coord_mode = "model" if runtime_visual else "css"
    effect_val = effect_kind if status in _FAILURE_STATUSES else None
    rec = build_receipt(
        status=status, commands=commands, actions=actions, visual=runtime_visual,
        goal=redact_text(job["goal"]) if job.get("goal") else "",
        url=redact_url(flow.get("last_url") or ""),
        viewport=flow.get("viewport") if isinstance(flow.get("viewport"), dict) else None,
        image=image_receipt_field(display_frame, coordinate_mode=coord_mode),
        screenshot_unchanged=bool(screenshot_unchanged) if runtime_visual else None,
        screenshot_reused=bool(screenshot_reused),
        effect_info=effect_info if (commands > 0 or not screenshot_reused) else {},
        effect=effect_val, error_code=cls["error_code"] if (status in _FAILURE_STATUSES or cls["error_code"] == "host_policy_refused") else None,
        progress=progress, budget=budget,
        handoff=handoff_pub, todo=flow.get("todo") or "",
        refusals=[r.get("code") for r in (report.get("refusals") or [])[:5] if isinstance(r, dict) and r.get("code")],
        **reminder,
    )
    if report.get("help_printed") and len(job.get("stdout_raw") or "") > (_STDOUT_HEAD + _STDOUT_TAIL):
        topic = report["help_printed"][0] if report["help_printed"] else ""
        rec["help"] = help_text(topic, coordinate_mode=coord_mode, visual=runtime_visual)
    return rec


def _metric_deltas(report: dict, pix: dict, progress: dict, budget: dict, status: str, cls: dict) -> dict:
    return {
        "screenshot_captures": 1 if pix.get("new_frame") is not None else 0,
        "screenshot_reuses": 1 if pix.get("screenshot_reused") else 0,
        "screenshot_unchanged": 1 if pix.get("screenshot_unchanged") else 0,
        "early_readbacks": int(report.get("early_readbacks") or 0),
        "view_cycles": 1 if progress.get("cycle") else 0,
        "progress_warnings": 1 if progress.get("hint") else 0,
        "budget_warnings": 1 if budget else 0,
        "refused_calls": int(cls["commands"] == 0 and status == "rejected"),
        "timeouts": 1 if status == "timeout" else 0,
    }


def _outer_result(job, proc, proc_rc, stdout_raw, log_path, display_frame, receipt) -> dict:
    out = {
        "success": proc_rc == 0,
        "exit_code": proc_rc,
        "output": redact_sensitive_text(truncate_stdout(stdout_raw, log_path), force=True),
    }
    if job.get("workspace"):
        out["workspace"] = job["workspace"]
    if job.get("session"):
        out["session"] = job["session"]
    out.update(job.get("extra_fields") or {})
    stderr_clean = redact_sensitive_text((proc.stderr if proc is not None else "").strip(), force=True)
    if stderr_clean:
        out["stderr"] = stderr_clean[:_STDERR_CAP] + ("\n… (stderr truncated)" if len(stderr_clean) > _STDERR_CAP else "")
    if display_frame and display_frame.get("path"):
        out["screenshot_path"] = display_frame["path"]
    out["receipt"] = receipt
    return out
