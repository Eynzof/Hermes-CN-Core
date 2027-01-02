"""Visual browser history hygiene and compaction-boundary deterministic state block.

Operates ONLY on the per-request copy of ``api_messages`` (never canonical ``messages``,
never ``agent.tools``, never tool-result files) and ONLY on ``browser_exec`` main-frame
image results carrying verifiable ``receipt.image.model_sha256`` metadata.

Cache-prefix policy (``eviction_aligned`` default):
- No window rewrite unless an eviction/compaction boundary actually fires.
- Rewrites are latched by ``tool_call_id`` in a set owned by the caller/agent (the same
  latch pattern as ``image_eviction_policy.outbound_retired_image_ids``), so already
  rewritten positions NEVER revert back to images on later turns and positions between
  boundaries stay byte-identical across requests.
- ``rolling_window`` is explicit opt-in and intentionally slides the window each request
  (documented cache-prefix cost).
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

REPEATED_IMAGE_PLACEHOLDER = "[Repeated screenshot omitted; pixels unchanged]"
EARLIER_IMAGE_PLACEHOLDER = "[Earlier screenshot omitted]"
BROWSER_STATE_MARKER = "Browser workflow state (deterministic JSON):"
_MODEL_SHA_RE = re.compile(r'"model_sha256"\s*:\s*"([0-9a-f]{64})"')


def _is_image_part(p: Any) -> bool:
    return isinstance(p, dict) and p.get("type") in ("image_url", "image")


def _parts_for(msg: dict) -> tuple[list, Any]:
    """Return (parts_list, raw_content_kind_source) without mutating msg."""
    content = msg.get("content")
    api_c = msg.get("api_content")
    for cand in (api_c, content):
        if isinstance(cand, dict) and cand.get("_multimodal"):
            parts = cand.get("content")
            if isinstance(parts, list):
                return parts, "multimodal_dict"
        if isinstance(cand, list):
            return cand, "list"
    return [], type(content).__name__


def _text_candidates(msg: dict) -> list[str]:
    out = []
    content = msg.get("content")
    if isinstance(content, dict) and isinstance(content.get("text_summary"), str):
        out.append(content["text_summary"])
    api_c = msg.get("api_content")
    if isinstance(api_c, dict) and isinstance(api_c.get("text_summary"), str):
        out.append(api_c["text_summary"])
    parts, _ = _parts_for(msg)
    for p in parts:
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
            out.append(p["text"])
    return out


def browser_main_frame_info(msg: Any) -> Optional[dict]:
    """Verifiable receipt.image.model_sha256 marker for a browser main-frame image tool message."""
    if not isinstance(msg, dict) or msg.get("role") != "tool":
        return None
    parts, _ = _parts_for(msg)
    if not any(_is_image_part(p) for p in parts):
        return None
    for txt in _text_candidates(msg):
        if "model_sha256" not in txt or "receipt" not in txt:
            continue
        try:
            obj = json.loads(txt)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("receipt"), dict):
            image = obj["receipt"].get("image")
            if isinstance(image, dict) and image.get("model_sha256"):
                return {"model_sha256": image["model_sha256"], "pixel_sha256": image.get("pixel_sha256")}
        m = _MODEL_SHA_RE.search(txt)
        if m:
            return {"model_sha256": m.group(1), "pixel_sha256": None}
    meta = msg.get("meta")
    if isinstance(meta, dict) and isinstance(meta.get("browser_frame"), dict):
        bf = meta["browser_frame"]
        if bf.get("model_sha256"):
            return {"model_sha256": bf["model_sha256"], "pixel_sha256": bf.get("pixel_sha256")}
    return None


def _replace_images_in_msg(msg: dict, placeholder: str) -> dict:
    parts, _ = _parts_for(msg)
    new_parts = [{"type": "text", "text": placeholder} if _is_image_part(p) else dict(p) for p in parts]
    new_msg = dict(msg)
    new_msg["content"] = new_parts
    from agent.turn_context import drop_stale_api_content
    drop_stale_api_content(new_msg)
    return new_msg


def _latched_set_for_agent(agent: Any, attr: str) -> set[str]:
    sid = getattr(agent, "session_id", None)
    held = getattr(agent, attr, None)
    if held is None or held[0] != sid:
        held = (sid, set())
        setattr(agent, attr, held)
    return held[1]


def apply_browser_history_for_agent(agent: Any, api_messages: list[dict], retired_ids: Optional[set]) -> int:
    """Hook called from turn_request_assembly right after evict_stale_outbound_tool_images."""
    from tools import browser_session_cloud as bsc
    from tools.browser_use_flow_io import merge_workflow_cfg

    sec = bsc.browser_section()
    wf = merge_workflow_cfg(sec.get("workflow") if isinstance(sec, dict) else None)
    if wf.get("mode") != "visual":
        return 0
    extra = _latched_set_for_agent(agent, "_browser_hist_extra_retired")
    prev_count = len(retired_ids or ())
    seen_key = "_browser_hist_prev_retired_count"
    prev_seen = getattr(agent, seen_key, None)
    # First call after construction: nothing to compare -> eviction trigger False on baseline.
    triggered = False if prev_seen is None else (prev_count > prev_seen)
    setattr(agent, seen_key, prev_count)
    return apply_browser_history(
        api_messages, wf, retired_ids=retired_ids, extra_retired_ids=extra,
        eviction_triggered=triggered, compaction_triggered=False)


def apply_browser_history(api_messages: list[dict], workflow_cfg: dict, *,
                          retired_ids: Optional[set] = None,
                          extra_retired_ids: Optional[set] = None,
                          eviction_triggered: bool = False,
                          compaction_triggered: bool = False) -> int:
    """Mutate request-copy list slots only; return number of messages rewritten.

    extra_retired_ids is the caller-held latched set of tool_call_ids already replaced by
    this policy on prior requests (pass a persistent set per session to keep positions
    byte-stable between eviction boundaries).
    """
    if workflow_cfg.get("mode") != "visual" or not isinstance(api_messages, list):
        return 0
    mode = workflow_cfg.get("history_window_mode") or "eviction_aligned"
    keep_n = max(1, _safe_int(workflow_cfg.get("history_images"), 3))
    retired = retired_ids or set()
    extra = extra_retired_ids if extra_retired_ids is not None else set()

    frames = _image_bearing_browser_indices(api_messages, retired)
    if not frames:
        return 0

    if mode == "rolling_window":
        keep_tcids = {tcid for _idx, tcid, _info in frames[-keep_n:]}
        target_tcids = {tcid for _idx, tcid, _info in frames if tcid not in keep_tcids}
    elif eviction_triggered or compaction_triggered:
        keep_tcids = {tcid for _idx, tcid, _info in frames[-keep_n:]}
        for _idx, tcid, _info in frames:
            if tcid not in keep_tcids and tcid:
                extra.add(tcid)
        target_tcids = set(extra)
    else:
        target_tcids = set(extra)

    if not target_tcids:
        return 0
    return _apply_placeholders(api_messages, frames, target_tcids)


def _safe_int(v: Any, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _image_bearing_browser_indices(api_messages: list, retired: set) -> list[tuple[int, str, dict]]:
    out = []
    for i, msg in enumerate(api_messages):
        info = browser_main_frame_info(msg)
        if not info:
            continue
        tcid = str(msg.get("tool_call_id") or f"__idx_{i}__")
        if tcid in retired:
            continue
        out.append((i, tcid, info))
    return out


def _apply_placeholders(api_messages: list[dict], frames: list, target_tcids: set) -> int:
    # Precompute newer neighbor pixel hash for repeated-pixel label on trimmed older frames.
    newer_pix_by_tcid: dict[str, Optional[str]] = {}
    last_newer_pix = None
    for _idx, tcid, info in reversed(frames):
        newer_pix_by_tcid[tcid] = last_newer_pix
        last_newer_pix = info.get("pixel_sha256") or last_newer_pix

    rewritten = 0
    for idx, tcid, _info in frames:
        if tcid not in target_tcids:
            continue
        orig_msg = api_messages[idx]
        newer_pix = newer_pix_by_tcid.get(tcid)
        my_pix = (browser_main_frame_info(orig_msg) or {}).get("pixel_sha256")
        ph = REPEATED_IMAGE_PLACEHOLDER if (my_pix and my_pix == newer_pix) else EARLIER_IMAGE_PLACEHOLDER
        new_msg = _replace_images_in_msg(orig_msg, ph)
        api_messages[idx] = new_msg
        rewritten += 1
    return rewritten


def append_compaction_state(summary: str, *, session_id: Optional[str] = None,
                            task_id: Optional[str] = None, messages: Optional[list] = None) -> str:
    """Append deterministic browser workflow JSON to a compaction summary (idempotent)."""
    from tools import browser_session_cloud as bsc
    from tools.browser_use_flow_io import merge_workflow_cfg

    if BROWSER_STATE_MARKER in summary:
        summary = summary.split(BROWSER_STATE_MARKER, 1)[0].rstrip()
    sec = bsc.browser_section()
    wf = merge_workflow_cfg(sec.get("workflow") if isinstance(sec, dict) else None)
    if wf.get("mode") != "visual":
        return summary
    block = build_compaction_browser_state(wf, session_id=session_id, task_id=task_id, messages=messages)
    if block is None:
        return summary
    return summary.rstrip() + "\n\n" + BROWSER_STATE_MARKER + "\n" + json.dumps(block, ensure_ascii=False)


def _file_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def build_compaction_browser_state(wf: dict, *, session_id: Optional[str] = None,
                                  task_id: Optional[str] = None, messages: Optional[list] = None) -> Optional[dict]:
    from hermes_constants import get_hermes_home
    from tools.browser_use_flow_budget import closeout_budget
    from tools.browser_use_flow_io import load_flow
    from tools.browser_use_flow_readback import readback_reminder
    from tools.browser_use_flow_receipt import redact_text, redact_url

    root = Path(get_hermes_home()) / "cache" / "browser-use" / "flows"
    if not root.is_dir():
        return None
    files = sorted(root.glob("*/flow.json"), key=_file_mtime, reverse=True)
    chosen = None
    chosen_fd = None
    for fp in files[:200]:
        try:
            flow = load_flow(fp.parent)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        key = flow.get("key") or {}
        if session_id is not None and str(key.get("session_id") or "") != str(session_id or ""):
            continue
        if task_id is not None and str(key.get("task_id") or "") != str(task_id):
            continue
        chosen, chosen_fd = flow, fp.parent
        break
    if chosen is None:
        return None

    frame = chosen.get("frame") or {}
    limit = max(0, _safe_int(wf.get("max_requests"), 0))
    used = _safe_int((chosen.get("counters") or {}).get("batches_used"), 0)
    reminder = readback_reminder(chosen)
    handoff = chosen.get("handoff")
    handoff_pub = None
    if isinstance(handoff, dict):
        ver = {}
        try:
            ver = json.loads((chosen_fd / "verification.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            ver = {}
        handoff_pub = {"before_url": handoff.get("before_url"), "after_url": handoff.get("after_url"),
                       "verification": ver.get("status", "pending") if isinstance(ver, dict) else "pending"}

    rec = chosen.get("recovery") or {}
    recovery_pub = None
    if isinstance(rec, dict) and rec.get("state") == "read_only":
        recovery_pub = {"state": "read_only", "reason": redact_text(rec.get("reason"))[:300]}

    recent = _recent_roundtrip_refs(messages or [], limit=4)
    return {
        "task_goal": redact_text(chosen.get("goal") or "") or None,
        "frame": {
            "url": redact_url(frame.get("url") or chosen.get("last_url") or ""),
            "css_viewport": frame.get("css_viewport") or [frame.get("css_width"), frame.get("css_height")],
            "sha256": frame.get("sha256"), "path": frame.get("path"), "model_size": frame.get("model_size"),
        },
        "todo": redact_text(chosen.get("todo") or ""),
        **reminder,
        "budget": closeout_budget(limit, used, bool(chosen.get("save_requested"))) or {"requests_used": used},
        **({"handoff": handoff_pub} if handoff_pub else {}),
        **({"recovery": recovery_pub} if recovery_pub else {}),
        "recent": recent,
    }


def _recent_roundtrip_refs(messages: list, limit: int = 4) -> list[dict]:
    refs = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = (tc.get("function") or {}).get("name")
                cid = str(tc.get("id") or "")[:16]
                if fn:
                    refs.append({"tool": str(fn), "tool_call_id": cid})
    return refs[-max(1, limit):]
