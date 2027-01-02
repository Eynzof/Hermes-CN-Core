"""Host post-processing after a visual child batch exits (or times out)."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from agent.redact import redact_sensitive_text
from tools import browser_use_view as view
from tools.browser_use_contract import ContractError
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
from tools.browser_use_flow_readback import record_goal_for_batch
from tools.browser_use_flow_receipt import (
    build_receipt,
    image_receipt_field,
    make_multimodal_result,
    redact_log_item,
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
    """Keep first 2 KiB + last 6 KiB (UTF-8 bytes) with exact plan truncation marker."""
    raw = (text or "").encode("utf-8")
    if len(raw) <= _STDOUT_HEAD + _STDOUT_TAIL:
        return text or ""
    head = raw[:_STDOUT_HEAD].decode("utf-8", errors="ignore")
    tail = raw[-_STDOUT_TAIL:].decode("utf-8", errors="ignore")
    return f"{head}\n… [stdout truncated: {len(text)} chars total, full log in {log_path}] …\n{tail}"


def load_batch_report(page_cfg: dict) -> tuple[dict, bool]:
    final_p = Path(page_cfg["batch_json_path"])
    if final_p.is_file():
        data = read_json(final_p, None)
        if isinstance(data, dict) and data.get("report_complete"):
            return data, True
    partial = read_json(page_cfg["batch_partial_json_path"], None)
    if isinstance(partial, dict):
        return partial, False
    final_any = read_json(final_p, None)
    if isinstance(final_any, dict):
        return final_any, False
    return {}, False


def _unfinished_dispatches(report: dict) -> bool:
    """Only ok=None (started and never returned) is an uncertain in-flight dispatch; ok=False is settled."""
    return any(isinstance(r, dict) and r.get("ok") is None for r in (report.get("dispatch_records") or []))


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
        status = "rejected" if (commands == 0 and not unfinished) else "stopped"
        return {"status": status, "effect": "unknown" if unfinished else "none",
                "error_code": refused_code, "message": msg, "uncertain": unfinished, "commands": commands}
    if report.get("checkpoint") and report_complete and proc_rc == 0:
        return {"status": "checkpoint", "effect": None, "error_code": None,
                "message": "", "uncertain": False, "commands": commands}
    if report_complete and proc_rc == 0:
        return {"status": "completed", "effect": None, "error_code": None,
                "message": "", "uncertain": False, "commands": commands}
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


def _capture_new_model_frame(job: dict, cfg: dict, report: dict, flow: dict) -> tuple[Optional[dict], Optional[str]]:
    rep_frame = report.get("frame")
    has_new = (bool(job["runtime_visual"]) and bool(report.get("frame_captured")) and isinstance(rep_frame, dict)
               and bool(rep_frame.get("path")) and Path(rep_frame["path"]).is_file())
    if not has_new:
        return None, report.get("frame_error")
    try:
        from tools.vision_tools_history_budget import resolve_embed_target_bytes
        edge = int(cfg["image_edge"]) if cfg.get("image_edge") is not None else 1024
        nf = view.prepare_model_frame(
            flow_dir=job["flow_dir"], orig_path=rep_frame["path"], meta=rep_frame,
            image_edge=edge, target_bytes=resolve_embed_target_bytes(),
            frame_seq=int(job["page_cfg"]["frame_seq"]), meta_path=job["page_cfg"].get("frame_meta_path"))
        flow["frame"] = nf
        flow["viewport"] = {
            "css_width": nf.get("css_width"), "css_height": nf.get("css_height"),
            "dpr": nf.get("dpr", 1), "pinned": bool(nf.get("pinned", False)),
        }
        return nf, None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.debug("model frame post-processing failed: %s", exc, exc_info=True)
        return None, f"frame post-processing failed: {type(exc).__name__}"


def _frame_and_pixels(job: dict, flow: dict, cfg: dict, report: dict, prev_frame: Optional[dict],
                      pending_dialogs: list) -> dict:
    runtime_visual = bool(job["runtime_visual"])
    out = {
        "new_frame": None, "display_frame": prev_frame, "screenshot_reused": False,
        "screenshot_unchanged": False, "image_changed": False, "url_changed": False,
        "effect_info": {}, "frame_error": report.get("frame_error"),
    }
    nf, ferr = _capture_new_model_frame(job, cfg, report, flow)
    if ferr:
        out["frame_error"] = ferr
    if nf is not None:
        out["new_frame"] = nf
        out["display_frame"] = nf
        flow["last_url"] = nf.get("url") or flow.get("last_url") or ""
        if prev_frame and prev_frame.get("path") and Path(prev_frame["path"]).is_file():
            eff_info, changed = view.pixel_diff(Path(prev_frame["path"]).read_bytes(), Path(nf["path"]).read_bytes())
            out["image_changed"] = changed
            out["screenshot_unchanged"] = not changed
            out["url_changed"] = (prev_frame.get("url") != nf.get("url"))
            if eff_info:
                eff_info["url_changed"] = bool(out["url_changed"])
            out["effect_info"] = eff_info
        return out

    prev_ok = bool(prev_frame and prev_frame.get("path") and Path(prev_frame["path"]).is_file())
    rep_url = report.get("last_url") or (prev_frame or {}).get("url") or flow.get("last_url") or ""
    url_same = (rep_url == (prev_frame or {}).get("url"))
    can_reuse = bool(prev_ok and url_same and not pending_dialogs)
    out["screenshot_reused"] = can_reuse
    out["display_frame"] = prev_frame if can_reuse else None
    out["screenshot_unchanged"] = bool(runtime_visual and can_reuse and not out["frame_error"])
    out["url_changed"] = bool(prev_frame and rep_url != prev_frame.get("url"))
    flow["last_url"] = rep_url or flow.get("last_url") or ""
    if can_reuse and not isinstance(flow.get("viewport"), dict):
        flow["viewport"] = {
            "css_width": prev_frame.get("css_width"), "css_height": prev_frame.get("css_height"),
            "dpr": prev_frame.get("dpr", 1), "pinned": False,
        }
    return out


def _prior_frame_valid_for_readback(pre_frame: Optional[dict], pre_last_url: Optional[str]) -> bool:
    if not pre_frame or not pre_frame.get("sha256") or not pre_frame.get("path"):
        return False
    if not Path(pre_frame["path"]).is_file():
        return False
    return pre_last_url is None or pre_last_url == pre_frame.get("url")


def _apply_child_readbacks_and_todo(job: dict, flow: dict, report: dict, pre_frame: Optional[dict]) -> tuple[bool, list]:
    changed_any = bool(job.get("readback_changed_pre"))
    rejected: list[str] = []
    frame_ok = _prior_frame_valid_for_readback(pre_frame, job.get("pre_last_url"))
    for vals in report.get("readback_accepted") or []:
        if not frame_ok:
            rejected.append("no valid prior frame bound to readback")
            continue
        try:
            ch, _ack = apply_and_record_readback(job["flow_dir"], flow, vals, pre_frame)
            changed_any = changed_any or ch
        except ContractError as exc:
            rejected.append(exc.message[:120])
    todo_req = report.get("todo_request")
    if isinstance(todo_req, str) and len(todo_req) <= 480:
        flow["todo"] = todo_req
    return changed_any, rejected


def _refresh_upload_guard_pixel(flow_dir: Path, flow: dict) -> None:
    """Update pixel baseline ONCE right after the memorizing upload's own frame, never on later batches."""
    ug_path = flow_dir / "upload_guard.json"
    if not ug_path.exists():
        return
    ug = read_json(ug_path, None)
    if not isinstance(ug, dict) or not isinstance(ug.get("single_input"), dict):
        return
    stored = ug["single_input"]
    if not stored.get("pixel_baseline_pending"):
        return
    cur_pix = (flow.get("frame") or {}).get("pixel_sha256")
    if cur_pix:
        stored["pixel_sha256"] = cur_pix
        stored["pixel_baseline_pending"] = False
        atomic_write_json(ug_path, ug)


def _build_batch_receipt(job, flow, cfg, report, cls, status, effect_kind, commands, actions,
                         display_frame, screenshot_reused, screenshot_unchanged, effect_info,
                         progress, budget, handoff_pub, reminder, report_complete, truncated_raw) -> dict:
    runtime_visual = bool(job["runtime_visual"])
    coord_mode = "model" if (runtime_visual and isinstance(display_frame, dict)
                             and display_frame.get("model_size")) else "css"
    effect_val = effect_kind if status in _FAILURE_STATUSES else None
    vp_pub = dict(flow.get("viewport")) if isinstance(flow.get("viewport"), dict) else {}
    if (job["page_cfg"].get("guard") or {}).get("script"):
        vp_pub["guard_injected"] = bool(report.get("guard_injected"))
    log_items = [redact_log_item(x) for x in (report.get("log") or [])[:10]]
    rec = build_receipt(
        status=status, commands=commands, actions=actions, visual=runtime_visual,
        goal=redact_text(job["goal"]) if job.get("goal") else "",
        url=redact_url(flow.get("last_url") or ""),
        viewport=vp_pub or None,
        image=image_receipt_field(display_frame, coordinate_mode=coord_mode),
        screenshot_unchanged=bool(screenshot_unchanged) if runtime_visual else None,
        screenshot_reused=bool(screenshot_reused),
        effect_info=effect_info,
        effect=effect_val,
        error_code=cls["error_code"] if status in _FAILURE_STATUSES else None,
        progress=progress, budget=budget,
        handoff=handoff_pub, todo=flow.get("todo") or "",
        log=log_items, log_truncation=True if report.get("log_truncation") else None,
        report_complete=False if not report_complete else None,
        refusals=[r.get("code") for r in (report.get("refusals") or [])[:5] if isinstance(r, dict) and r.get("code")],
        **reminder,
    )
    _attach_receipt_diagnostics(rec, report, status, truncated_raw)
    return rec


def _attach_receipt_diagnostics(rec: dict, report: dict, status: str, truncated_raw: str) -> None:
    if status in _FAILURE_STATUSES and report.get("error_trace"):
        rec["error_trace"] = redact_text(report["error_trace"])[:1200]
    if report.get("frame_error"):
        rec["frame_error"] = redact_text(report["frame_error"])
    if report.get("skipped_uploads"):
        rec["skipped_already_dispatched"] = True
    printed = [h for h in (report.get("help_printed") or []) if isinstance(h, str) and h]
    if printed:
        missing = [h for h in dict.fromkeys(printed) if h not in truncated_raw]
        if missing:
            rec["help"] = "\n\n".join(missing)


def _metric_deltas(report: dict, pix: dict, progress: dict, budget: dict, status: str,
                   rec_marked: bool, elapsed_s: float) -> dict:
    refusals = len(report.get("refusals") or [])
    if not refusals and status in ("rejected", "stopped") and report.get("uncaught_refused"):
        refusals = 1
    return {
        "screenshot_captures": 1 if pix.get("new_frame") is not None else 0,
        "screenshot_reuses": 1 if pix.get("screenshot_reused") else 0,
        "screenshot_unchanged": 1 if pix.get("screenshot_unchanged") else 0,
        "early_readbacks": int(report.get("early_readbacks") or 0),
        "view_cycles": 1 if progress.get("cycle") else 0,
        "progress_warnings": 1 if progress.get("hint") else 0,
        "budget_warnings": 1 if budget else 0,
        "refused_calls": refusals,
        "timeouts": 1 if status == "timeout" else 0,
        "recovery_marked": 1 if rec_marked else 0,
        "batch_time_s": round(max(0.0, elapsed_s), 4),
    }


def _model_message(cls: dict, status: str, pix: dict, handoff_pub: Optional[dict],
                   skipped_uploads: int, rb_rejected: list, page_cfg: dict) -> str:
    parts = [redact_text(cls["message"])] if (status in _FAILURE_STATUSES and cls.get("message")) else []
    if status == "timeout":
        parts.append(
            f"Browser batch timed out (outer timeout {page_cfg.get('outer_remaining_s')}s, "
            f"internal deadline {page_cfg.get('deadline_s')}s). The browser daemon may still be working; "
            "do not replay uncertain actions; run host reconcile before further input.")
    if pix.get("frame_error"):
        parts.append(f"Viewport capture unavailable ({redact_text(pix['frame_error'])}); do not trust stale coordinates.")
    if skipped_uploads:
        parts.append("Upload skipped: files already dispatched for this work_id (no re-upload sent).")
    if rb_rejected:
        parts.append(f"{len(rb_rejected)} page.readback entry(ies) rejected by host validation.")
    if handoff_pub:
        return HANDOFF_RECEIPT_NOTE
    return " ".join(p for p in parts if p)


def _outer_result(job, proc, proc_rc, output_redacted: str, receipt: dict) -> dict:
    out = {"success": proc_rc == 0, "exit_code": proc_rc, "output": output_redacted}
    if job.get("workspace"):
        out["workspace"] = job["workspace"]
    if job.get("session"):
        out["session"] = job["session"]
    out.update(job.get("extra_fields") or {})
    stderr_clean = redact_sensitive_text((proc.stderr if proc is not None else "").strip(), force=True)
    if stderr_clean:
        out["stderr"] = stderr_clean[:_STDERR_CAP] + ("\n… (stderr truncated)" if len(stderr_clean) > _STDERR_CAP else "")
    img = receipt.get("image") if isinstance(receipt.get("image"), dict) else {}
    if img.get("path"):
        out["screenshot_path"] = img["path"]
    out["receipt"] = receipt
    return out


def _progress_for_batch(flow, job, report, pix, commands, actions, dialog_changed, status, rb_changed) -> dict:
    non_temp_edit = bool(report.get("typed")) or bool({"upload", "drag"} & set(actions))
    image_changed = bool(pix["image_changed"]) or (pix.get("new_frame") is not None and job.get("pre_frame") is None)
    return record_progress(
        flow, code_hash=code_digest(job["model_code"]), commands=commands, actions=actions,
        image_changed=image_changed, url_changed=bool(pix["url_changed"]), dialog_changed=dialog_changed,
        viewport_changed=bool(pix["effect_info"].get("viewport_changed")),
        pixel_sha256=(flow.get("frame") or {}).get("pixel_sha256"), non_temp_edit=non_temp_edit,
        save=bool(job.get("save")), succeeded=status in ("completed", "checkpoint"), readback_changed=rb_changed)


def _maybe_handoff(job, flow_dir, flow, before_url, new_frame, status, proc_rc, report_complete,
                   screenshot_reused, pix, pending_dialogs):
    after_url = (new_frame or {}).get("url") or ""
    ok = confirm_save_handoff(
        save=bool(job.get("save")), runtime_visual=bool(job["runtime_visual"]),
        status=status, exit_code=proc_rc, report_complete=report_complete,
        before_url=before_url, after_url=after_url,
        screenshot_reused=screenshot_reused, frame_path=(new_frame or {}).get("path") or "",
        frame_error=pix.get("frame_error"), pending_dialogs=pending_dialogs)
    if not ok:
        return None
    return write_handoff(flow_dir, flow, before_url, after_url, new_frame["path"], new_frame.get("sha256") or "")


def _want_image(job: dict, cfg: dict, pix: dict, handoff_pub: Optional[dict], flow: dict) -> bool:
    df = pix.get("display_frame")
    first_image = not flow.get("last_attached_pixel_sha")
    return bool(
        job["runtime_visual"] and df and pix.get("new_frame") is not None
        and (not pix["screenshot_unchanged"] or pix["url_changed"] or first_image or handoff_pub
             or bool(cfg.get("attach_unchanged_image")))
    )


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
    status, effect_kind, commands = cls["status"], cls["effect"], cls["commands"]
    actions = report.get("actions") or {}

    bnum = int(page_cfg["frame_seq"])
    log_path = _save_batch_log(flow_dir, bnum, stdout_raw)
    prev_frame = job.get("pre_frame")
    rec_marked = status in ("timeout",) or bool(cls["uncertain"])
    upload_mgr = job.get("upload_mgr")
    if rec_marked:
        reason = f"{status}: " + (cls["message"] or cls["error_code"] or "unconfirmed batch outcome")
        mark_recovery(flow_dir, flow, reason, upload_manager=upload_mgr)
    else:
        settle_inflight_uploads(flow_dir, manager=upload_mgr)

    pending_dialogs = pending_dialogs_for_task(job.get("task_id")) if job.get("runtime_visual") else []
    current_dialog_ids = [str(d.get("id") or "") for d in pending_dialogs]
    dialog_changed = current_dialog_ids != list(flow.get("last_dialog_ids") or [])
    flow["last_dialog_ids"] = current_dialog_ids

    pix = _frame_and_pixels(job, flow, cfg, report, prev_frame, pending_dialogs)
    new_frame, screenshot_reused = pix["new_frame"], pix["screenshot_reused"]
    rb_changed, rb_rejected = _apply_child_readbacks_and_todo(job, flow, report, prev_frame)
    record_goal_for_batch(flow, goal=job.get("goal"), report=report, status=status)
    _refresh_upload_guard_pixel(flow_dir, flow)
    if (flow_dir / "upload_guard.json").exists():
        from tools.browser_use_uploads import invalidate_single_input_on_clicks
        invalidate_single_input_on_clicks(flow_dir, report)

    progress = _progress_for_batch(flow, job, report, pix, commands, actions, dialog_changed, status, rb_changed)
    limit = max(0, int(cfg.get("max_requests") or 0))
    used_now = int(flow.get("counters", {}).get("batches_used") or 0)
    budget = closeout_budget(limit, used_now, bool(flow.get("save_requested")))

    before_url = job.get("pre_url") or report.get("pre_batch_url") or ""
    handoff_pub = _maybe_handoff(job, flow_dir, flow, before_url, new_frame, status, proc_rc, report_complete,
                                 screenshot_reused, pix, pending_dialogs)
    reminder = write_progress_json(flow_dir, flow)
    flow["last_receipt_status"] = status

    truncated_raw = truncate_stdout(stdout_raw, log_path)
    receipt = _build_batch_receipt(
        job, flow, cfg, report, cls, status, effect_kind, commands, actions,
        pix["display_frame"], screenshot_reused, pix["screenshot_unchanged"], pix["effect_info"],
        progress, budget, handoff_pub, reminder, report_complete, truncated_raw)
    if job.get("save") and not job["runtime_visual"]:
        receipt["save_note"] = "handoff unavailable without runtime visual frame; save flag recorded only"
    if rb_rejected:
        receipt["readback_rejected"] = [redact_text(x) for x in rb_rejected[:5]]
    msg_for_model = _model_message(cls, status, pix, handoff_pub,
                                  int(report.get("skipped_uploads") or 0), rb_rejected, page_cfg)
    if msg_for_model:
        receipt["message"] = msg_for_model
    if bool(cfg.get("require_final_result")) and status in ("completed", "checkpoint"):
        receipt["final_result_hint"] = (
            "When browser work is done, report completion on browser_exec with code='' and "
            "final_result={'status': 'completed'|'partial'|'blocked'}.")

    elapsed = (time.time() - float(job["batch_started_epoch"])) if job.get("batch_started_epoch") else 0.0
    update_metrics(flow_dir, flow, _metric_deltas(report, pix, progress, budget, status, rec_marked, elapsed), status)

    outer = _outer_result(job, proc, proc_rc, redact_sensitive_text(truncated_raw, force=True), receipt)
    want_image = _want_image(job, cfg, pix, handoff_pub, flow)
    if want_image:
        flow["last_attached_pixel_sha"] = pix["display_frame"].get("pixel_sha256") or ""
    save_flow(flow_dir, flow)
    if want_image:
        model_bytes = view.cached_model_bytes(pix["display_frame"].get("model_sha256") or "")
        if model_bytes:
            df = pix["display_frame"]
            return make_multimodal_result(
                outer, model_bytes, df.get("mime") or "image/png", model_sha256=df["model_sha256"],
                pixel_sha256=df.get("pixel_sha256") or "", screenshot_path=df["path"])
    return tool_result(outer)
