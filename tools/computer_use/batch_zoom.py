"""Batch execution and region zoom handlers for ``computer_use``."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from tools.computer_use import ax_diff
from tools.computer_use.backend import ActionResult
from tools.vision_tools_image_prep import _crop_image_region

_BATCH_INHERITED_KEYS = ("mode", "app", "pid", "window_id", "delivery_mode", "bring_to_front")


def batch_max_steps() -> int:
    try:
        return max(1, min(50, int(ax_diff.cu_config_value("batch_max_steps", 15))))
    except (TypeError, ValueError):
        return 15


def plan_batch(
    args: dict[str, Any],
    actions: Mapping[str, Any],
    reject_unsafe: Callable[[str, dict[str, Any]], Optional[str]],
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """Validate every batch step up front (fail-closed) -> ``(error_json, merged_steps)``."""
    raw = args.get("steps")
    if not isinstance(raw, list) or not raw:
        return json.dumps({"error": "batch requires a non-empty `steps` array"}), []
    limit = batch_max_steps()
    if len(raw) > limit:
        return json.dumps({"error": f"batch has {len(raw)} steps; max {limit}"}), []
    defaults = {k: args.get(k) for k in _BATCH_INHERITED_KEYS if args.get(k) is not None}
    steps: list[dict[str, Any]] = []
    for idx, step in enumerate(raw):
        if not isinstance(step, dict):
            return json.dumps({"error": f"step {idx}: must be an object"}), []
        step_action = str(step.get("action") or "").strip().lower()
        if step_action == "batch":
            return json.dumps({"error": f"step {idx}: nested batch is not allowed"}), []
        if step_action not in actions:
            return json.dumps({"error": f"step {idx}: unknown action {step_action!r}"}), []
        merged = {**defaults, **step}
        merged["action"] = step_action
        if step_action == "capture" and "mode" not in step and "mode" not in defaults:
            merged["mode"] = "ax"
        err = reject_unsafe(step_action, merged)
        if err is not None:
            detail = err
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                parsed = json.loads(err)
                if isinstance(parsed, dict) and parsed.get("error"):
                    detail = str(parsed["error"])
            return json.dumps({"error": f"step {idx}: {detail}", "step": idx}), []
        steps.append(merged)
    return None, steps


def collect_approvals(
    action: str,
    args: dict[str, Any],
    actions: Mapping[str, Any],
    batch_steps: list[dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    """Ordered, deduplicated ``(scope, approval_args)`` pairs required before executing ``action``."""
    raw: list[tuple[str, dict[str, Any]]] = []
    if action in actions and actions[action].destructive:
        raw.append((action, args))
    if args.get("bring_to_front") or (action == "focus_app" and args.get("raise_window")):
        raw.append(("bring_to_front", args))
    for step in batch_steps:
        step_action = step["action"]
        spec = actions.get(step_action)
        if spec is not None and spec.destructive:
            raw.append((step_action, step))
        if step.get("bring_to_front") or (step_action == "focus_app" and step.get("raise_window")):
            raw.append(("bring_to_front", step))
    seen: set[tuple[str, str]] = set()
    ordered: list[tuple[str, dict[str, Any]]] = []
    for scope, approval_args in raw:
        mode = "foreground" if approval_args.get("delivery_mode") == "foreground" else "background"
        if (scope, mode) in seen:
            continue
        seen.add((scope, mode))
        ordered.append((scope, approval_args))
    return ordered


def _step_result_summary(result: Any, text_response: Callable[[ActionResult], str]) -> str:
    if isinstance(result, ActionResult):
        result = text_response(result)
    if isinstance(result, dict):
        if result.get("_multimodal"):
            return str(result.get("text_summary") or "")[:400]
        return json.dumps({k: v for k, v in result.items() if k != "content"}, ensure_ascii=False)[:400]
    return str(result)[:400]


def _step_failure_reason(result: Any, text_response: Callable[[ActionResult], str]) -> Optional[str]:
    """Return the first failed/unverified reason for a batch step result (None = continue)."""
    if isinstance(result, ActionResult):
        result = text_response(result)
    if isinstance(result, dict):
        if result.get("_multimodal"):
            return None
        parsed = result
    else:
        try:
            parsed = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("ok") is False:
        return str(parsed.get("error") or parsed.get("message") or "step failed")
    if parsed.get("error"):
        return str(parsed["error"])
    if parsed.get("verified") is False:
        return str(parsed.get("message") or "step unverified")
    verdict = parsed.get("verdict")
    if isinstance(verdict, dict) and verdict.get("decision") == "escalate":
        return str(verdict.get("hint") or parsed.get("message") or "step requires escalation")
    return None


def _invoke_step(
    backend: Any,
    step_action: str,
    step_args: dict[str, Any],
    *,
    actions: Mapping[str, Any],
    input_target_mismatch: Callable[[Any, str], Optional[str]],
    input_target_id_refusal: Callable[[Any, str, dict[str, Any]], Optional[str]],
    fence: Callable[[], None],
    session_id: Optional[str],
) -> Any:
    spec = actions.get(step_action)
    if spec is None:
        return json.dumps({"error": f"unknown action {step_action!r}"})
    if step_action == "batch":
        return json.dumps({"error": "nested batch is not allowed"})
    if spec.input and isinstance(requested_app := step_args.get("app"), str) and requested_app.strip():
        if (mismatch := input_target_mismatch(backend, requested_app)) is not None:
            return json.dumps({
                "ok": False,
                "action": step_action,
                "code": "input_target_mismatch",
                "error": f"{step_action} would go to the current target {mismatch!r}, not {requested_app.strip()!r}",
            })
    if spec.input and (refusal := input_target_id_refusal(backend, step_action, step_args)) is not None:
        return refusal
    if spec.input:
        return spec.handler(
            backend,
            step_action,
            step_args,
            delivery_mode=step_args.get("delivery_mode"),
            bring_to_front=bool(step_args.get("bring_to_front")),
        )
    return spec.handler(backend, step_action, step_args, fence=fence, session_id=session_id)


def do_batch(
    backend: Any,
    args: dict[str, Any],
    *,
    actions: Mapping[str, Any],
    reject_unsafe: Callable[[str, dict[str, Any]], Optional[str]],
    input_target_mismatch: Callable[[Any, str], Optional[str]],
    input_target_id_refusal: Callable[[Any, str, dict[str, Any]], Optional[str]],
    text_response: Callable[[ActionResult], str],
    fence: Callable[[], None],
    session_id: Optional[str],
) -> str:
    """Execute pre-validated batch steps sequentially, halting on the first failed or unverified step."""
    err, steps = plan_batch(args, actions, reject_unsafe)
    if err is not None:
        return err
    results: list[str] = []
    completed = 0
    failed_at: Optional[int] = None
    reason: Optional[str] = None
    for idx, step in enumerate(steps):
        fence()
        step_args = {k: v for k, v in step.items() if k != "action"}
        step_args["capture_after"] = False
        try:
            res = _invoke_step(
                backend,
                step["action"],
                step_args,
                actions=actions,
                input_target_mismatch=input_target_mismatch,
                input_target_id_refusal=input_target_id_refusal,
                fence=fence,
                session_id=session_id,
            )
        except Exception as exc:  # health: allow BLE001 -- fail the step closed and report it in the batch result
            failed_at, reason = idx, f"{type(exc).__name__}: {exc}"
            break
        results.append(_step_result_summary(res, text_response))
        why = _step_failure_reason(res, text_response)
        if why:
            failed_at, reason = idx, why
            break
        completed += 1
    diff_text = ax_diff.post_action_ax_diff(backend, session_id, fence)
    return json.dumps({
        "completed_steps": completed,
        "total_steps": len(steps),
        "failed_at": failed_at,
        "reason": reason,
        "results": results,
        "diff": diff_text or None,
    })


def _encode_zoom_image(raw: bytes, width: int, height: int, max_dim: int) -> tuple[bytes, str, int, int]:
    """Downscale only when the crop exceeds ``max_dim``; returns ``(bytes, mime, w, h)``."""
    try:
        from PIL import Image  # health: allow PLC0415 -- Pillow is an optional image dependency
        with Image.open(BytesIO(raw)) as img:
            if max(img.size) <= max_dim:
                return raw, "image/png", img.size[0], img.size[1]
            out = BytesIO()
            img.thumbnail((max_dim, max_dim))
            img.save(out, format="PNG")
            return out.getvalue(), "image/png", img.size[0], img.size[1]
    except Exception:  # health: allow BLE001 -- undecodable crop falls back to original bytes
        return raw, "image/png", width, height


def do_zoom(
    args: dict[str, Any],
    *,
    max_vision_dim: int,
    session_id: Optional[str] = None,
) -> Any:
    """Crop the latest cached full-res frame to ``region=[x1, y1, x2, y2]`` and return the coordinate mapping."""
    region = args.get("region")
    if not (
        isinstance(region, (list, tuple))
        and len(region) == 4
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in region)
    ):
        return json.dumps({"error": "zoom requires region=[x1, y1, x2, y2] as four numbers"})
    entry = ax_diff.get_full_frame(session_id)
    if entry is None or not getattr(entry.get("cap"), "png_b64", None):
        return json.dumps({"error": "capture first: action='zoom' needs a prior full capture in this session"})
    for field in ("pid", "window_id"):
        wanted = args.get(field)
        if wanted is not None and entry.get(field) is not None and wanted != entry.get(field):
            return json.dumps({"error": "capture first: no prior capture for that window"})
    cap = entry["cap"]
    try:
        src_bytes = base64.b64decode(cap.png_b64, validate=False)
    except (ValueError, TypeError) as exc:
        return json.dumps({"error": f"zoom failed: {exc}"})

    window_w = int(getattr(cap, "width", 0) or 0)
    window_h = int(getattr(cap, "height", 0) or 0)
    src_path: Optional[str] = None
    crop_path: Optional[Path] = None
    try:
        from PIL import Image  # health: allow PLC0415 -- Pillow is an optional image dependency
        with Image.open(BytesIO(src_bytes)) as img:
            img_w, img_h = img.size
        window_w = window_w or img_w
        window_h = window_h or img_h
        sx = img_w / float(window_w)
        sy = img_h / float(window_h)
        img_region = [float(region[0]) * sx, float(region[1]) * sy, float(region[2]) * sx, float(region[3]) * sy]
        fd, src_path = tempfile.mkstemp(suffix=".png", prefix="hermes_zoom_src_")
        os.close(fd)
        Path(src_path).write_bytes(src_bytes)
        offset: dict[str, Any] = {}
        crop_path, _mime, crop_err = _crop_image_region(Path(src_path), img_region, offset_out=offset)
        if crop_err or crop_path is None:
            return json.dumps({"error": crop_err or "zoom crop failed"})
        crop_raw = Path(crop_path).read_bytes()
        crop_w = int(offset.get("width") or img_w)
        crop_h = int(offset.get("height") or img_h)
        raw_out, mime_out, new_w, new_h = _encode_zoom_image(crop_raw, crop_w, crop_h, max_vision_dim)
        origin_x = float(offset.get("x") or 0) / sx if sx else float(offset.get("x") or 0)
        origin_y = float(offset.get("y") or 0) / sy if sy else float(offset.get("y") or 0)
        crop_win_w = crop_w / sx if sx else float(crop_w)
        crop_win_h = crop_h / sy if sy else float(crop_h)
        scale_x = (crop_win_w / new_w) if new_w else 1.0
        scale_y = (crop_win_h / new_h) if new_h else 1.0
    except Exception as exc:  # health: allow BLE001 -- surface zoom errors cleanly to the model
        return json.dumps({"error": f"zoom failed: {exc}"})
    finally:
        for temp_path in (crop_path, src_path):
            if temp_path:
                with contextlib.suppress(OSError):
                    os.unlink(str(temp_path))

    summary = json.dumps({
        "mode": "zoom",
        "region": list(region),
        "crop_size": [crop_w, crop_h],
        "image_size": [new_w, new_h],
        "origin_x": origin_x,
        "origin_y": origin_y,
        "scale_x": scale_x,
        "scale_y": scale_y,
        "mapping": "window_x = origin_x + zoomed_x * scale_x; window_y = origin_y + zoomed_y * scale_y",
    })
    img_b64 = base64.b64encode(raw_out).decode("ascii")
    return {
        "_multimodal": True,
        "content": [
            {"type": "text", "text": summary},
            {"type": "image_url", "image_url": {"url": f"data:{mime_out};base64,{img_b64}"}},
        ],
        "text_summary": summary,
        "meta": {
            "mode": "zoom",
            "origin_x": origin_x,
            "origin_y": origin_y,
            "scale_x": scale_x,
            "scale_y": scale_y,
            "crop_size": [crop_w, crop_h],
        },
    }
