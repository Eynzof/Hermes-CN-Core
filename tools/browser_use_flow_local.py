"""Pure local visual reports (``code=""``): completion gate and readback-only receipt.

Never starts a subprocess or touches the browser.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from tools.browser_use_flow import update_metrics, write_progress_json
from tools.browser_use_flow_budget import closeout_budget
from tools.browser_use_flow_io import read_json, save_flow
from tools.browser_use_flow_readback import readback_reminder, required_readback_list
from tools.browser_use_flow_receipt import (
    build_receipt,
    image_receipt_field,
    redact_text,
    redact_url,
)
from tools.registry import tool_error, tool_result


def _common_local_receipt(flow: dict, *, status: str, goal: Optional[str], runtime_visual: bool,
                          limit: int, used: int) -> dict:
    frame = flow.get("frame")
    viewport = flow.get("viewport") if isinstance(flow.get("viewport"), dict) else None
    reminder = readback_reminder(flow)
    return build_receipt(
        status=status,
        commands=0,
        visual=bool(runtime_visual),
        goal=redact_text(goal) if goal else "",
        url=redact_url(flow.get("last_url") or (frame or {}).get("url") or ""),
        viewport=viewport,
        image=image_receipt_field(frame, coordinate_mode="model" if runtime_visual else "css"),
        screenshot_reused=True,
        screenshot_unchanged=True if (runtime_visual and frame) else None,
        budget=closeout_budget(limit, used, bool(flow.get("save_requested"))),
        todo=flow.get("todo") or "",
        **reminder,
    )


def _handoff_public(handoff: dict) -> dict:
    return {
        "before_url": handoff.get("before_url") or "",
        "after_url": handoff.get("after_url") or "",
        "verification": handoff.get("verification") or "pending",
    }


def _recovery_public(flow_dir: Any, flow: dict) -> Optional[dict]:
    rec = flow.get("recovery") if isinstance(flow.get("recovery"), dict) else {}
    if rec.get("state") != "read_only":
        disk = read_json(Path(flow_dir) / "recovery.json", None)
        rec = disk if isinstance(disk, dict) else rec
    if rec.get("state") == "read_only":
        return {"state": "read_only", "reason": redact_text(rec.get("reason") or "")[:300]}
    return None


def run_local_report(flow_dir: Any, flow: dict, cfg: dict, *,
                     goal: Optional[str], final_result: Optional[dict],
                     session: str, runtime_visual: bool) -> str:
    limit = max(0, int(cfg.get("max_requests") or 0))
    used = int(flow.get("counters", {}).get("batches_used") or 0)

    if final_result is None:
        flow["counters"]["batches_used"] = used + 1
        used += 1
        receipt = _common_local_receipt(flow, status="checkpoint", goal=goal,
                                        runtime_visual=runtime_visual, limit=limit, used=used)
        rec_pub = _recovery_public(flow_dir, flow)
        if rec_pub:
            receipt["recovery"] = rec_pub
        update_metrics(flow_dir, flow, {"budget_warnings": 1 if receipt.get("budget") else 0}, "checkpoint")
        save_flow(flow_dir, flow)
        write_progress_json(flow_dir, flow)
        outer = {"success": True, "exit_code": 0, "receipt": receipt}
        if session:
            outer["session"] = session
        return tool_result(outer)

    req_missing = required_readback_list(flow)
    fr_status = final_result["status"]

    refusal = _completion_gate_refusal(flow, req_missing, fr_status, limit, used)
    if refusal is not None:
        return refusal

    out_status, fr_obj = _resolved_final_values(flow, final_result, req_missing, limit, used)
    flow["counters"]["final_results"] = int(flow["counters"].get("final_results") or 0) + 1
    receipt = _common_local_receipt(flow, status=out_status, goal=goal,
                                    runtime_visual=runtime_visual, limit=limit, used=used)
    receipt["final_result"] = fr_obj
    if flow.get("handoff"):
        receipt["handoff"] = _handoff_public(flow["handoff"])
    rec_pub = _recovery_public(flow_dir, flow)
    if rec_pub:
        receipt["recovery"] = rec_pub
    update_metrics(flow_dir, flow, {"budget_warnings": 1 if receipt.get("budget") else 0}, out_status)
    save_flow(flow_dir, flow)
    write_progress_json(flow_dir, flow)
    outer = {"success": True, "exit_code": 0, "receipt": receipt}
    if session:
        outer["session"] = session
    return tool_result(outer)


def _completion_gate_refusal(flow: dict, req_missing: list, fr_status: str, limit: int, used: int) -> Optional[str]:
    if flow.get("handoff") or fr_status != "completed" or not req_missing:
        return None
    if limit > 0 and used >= limit:
        return None  # budget exhausted degrades to partial instead of refusing
    labels = [redact_text(c) for c in req_missing[:32]]
    return tool_error(
        f"Completion not recorded: readback required for {', '.join(labels)}. "
        "Use code='' with readback={...} from the previous screenshot first.",
        code="readback_required", status="rejected", commands=0, readback_required=labels,
    )


def _resolved_final_values(flow: dict, final_result: dict, req_missing: list, limit: int, used: int) -> tuple[str, dict]:
    fr_status = final_result["status"]
    explanation = str(final_result.get("explanation") or "")
    fr_obj = {"status": fr_status, **({"explanation": redact_text(explanation)} if explanation else {})}
    out_status = fr_status

    if flow.get("handoff"):
        return out_status, fr_obj

    if req_missing and (fr_status == "partial" or (fr_status == "completed" and limit > 0 and used >= limit)):
        note = f"Unconfirmed required readbacks: {', '.join(redact_text(c) for c in req_missing[:32])}."
        full_ex = f"{note} {explanation}".strip()
        out_status = "partial"
        fr_obj = {"status": "partial", "explanation": redact_text(full_ex)}
    return out_status, fr_obj
