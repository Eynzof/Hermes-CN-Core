"""P3 browser_exec main-frame image history hygiene and deterministic compaction state."""

from __future__ import annotations

import copy
import json

import pytest

from agent.browser_history import (
    BROWSER_STATE_MARKER,
    EARLIER_IMAGE_PLACEHOLDER,
    append_compaction_state,
    apply_browser_history,
)
from tools.browser_use_flow_receipt import make_multimodal_result


def _browser_tool_msg(i: int, pix: str | None = None) -> dict:
    sha = f"{i:064x}"
    psha = pix or f"{i+100:064x}"
    env = make_multimodal_result(
        {"success": True, "receipt": {"status": "completed", "image": {"model_sha256": sha, "pixel_sha256": psha}}},
        b"PNG_BYTES_" + str(i).encode(), "image/png", model_sha256=sha, pixel_sha256=psha, screenshot_path=f"/orig/{i}.png")
    return {"role": "tool", "tool_call_id": f"tc-{i}", "content": env}


def _user_img_msg():
    return {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,USER"}}]}


def _vision_tool_msg():
    return {"role": "tool", "tool_call_id": "vision-1",
            "content": [{"type": "text", "text": "vision description"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,VISION"}}]}


def _has_img(msg) -> bool:
    content = msg.get("content")
    if isinstance(content, dict) and content.get("_multimodal"):
        parts = content.get("content") or []
    elif isinstance(content, list):
        parts = content
    else:
        parts = []
    return any(isinstance(p, dict) and p.get("type") in ("image_url", "image") for p in parts)


def test_default_eviction_aligned_prefix_byte_identical_without_eviction():
    canonical = []
    for i in range(6):
        canonical.append({"role": "assistant", "content": f"step {i}"})
        canonical.append(_browser_tool_msg(i))
    snapshot = copy.deepcopy(canonical)
    wf = {"mode": "visual", "history_window_mode": "eviction_aligned", "history_images": 2}

    req1 = list(canonical)
    assert apply_browser_history(req1, wf, retired_ids=set(), extra_retired_ids=set(), eviction_triggered=False) == 0

    # Next turn canonical grows by a new round; old positions must remain byte-identical in request copy.
    canonical_turn2 = canonical + [{"role": "assistant", "content": "next"}, _browser_tool_msg(99)]
    req2 = list(canonical_turn2)
    assert apply_browser_history(req2, wf, retired_ids=set(), extra_retired_ids=set(), eviction_triggered=False) == 0
    assert all(json.dumps(req2[i], sort_keys=True) == json.dumps(req1[i], sort_keys=True) for i in range(len(req1)))
    assert canonical == snapshot, "canonical messages mutated"


def test_eviction_aligned_latched_window_rides_eviction_breakpoint_and_never_reverts():
    canonical = []
    for i in range(8):
        canonical.append(_browser_tool_msg(i))
    snapshot = copy.deepcopy(canonical)
    wf = {"mode": "visual", "history_window_mode": "eviction_aligned", "history_images": 3}
    extra: set[str] = set()
    retired = {f"tc-{i}" for i in range(3)}  # pretend eviction retired oldest 3 tool_call ids

    # Non-trigger turn even with non-empty retired set -> nothing added to extra, prefix unchanged.
    req_pre = list(canonical)
    apply_browser_history(req_pre, wf, retired_ids=retired, extra_retired_ids=extra, eviction_triggered=False)
    assert extra == set()

    # Trigger turn (eviction fired): window target keep newest 3 non-retired browser images.
    req_t = list(canonical)
    changed = apply_browser_history(req_t, wf, retired_ids=retired, extra_retired_ids=extra, eviction_triggered=True)
    assert changed > 0 and len(extra) > 0
    kept = [m for m in req_t if m.get("tool_call_id") not in retired and _has_img(m)]
    assert len(kept) == 3, "target history_images=3 keeps newest 3 non-retired browser frames"

    # Subsequent non-eviction turn: all positions from trigger turn remain byte-identical (no revert!).
    grown = canonical + [_browser_tool_msg(50)]
    req_next = list(grown)
    apply_browser_history(req_next, wf, retired_ids=retired, extra_retired_ids=extra, eviction_triggered=False)
    assert all(json.dumps(req_next[i], sort_keys=True) == json.dumps(req_t[i], sort_keys=True) for i in range(len(req_t)))
    assert canonical == snapshot


def test_only_browser_main_frames_touched_not_user_or_vision_images():
    wf = {"mode": "visual", "history_window_mode": "rolling_window", "history_images": 1}
    msgs = [_user_img_msg(), _browser_tool_msg(1), _vision_tool_msg(), _browser_tool_msg(2), _browser_tool_msg(3)]
    before_user = copy.deepcopy(msgs[0])
    before_vision = copy.deepcopy(msgs[2])
    extra: set[str] = set()
    n = apply_browser_history(msgs, wf, extra_retired_ids=extra, eviction_triggered=False)
    assert n >= 2
    assert msgs[0] == before_user and msgs[2] == before_vision
    assert _has_img(msgs[4]) is True


def test_classic_mode_history_untouched_even_with_options_set():
    msgs = [_browser_tool_msg(1), _browser_tool_msg(2), _browser_tool_msg(3)]
    snap = copy.deepcopy(msgs)
    n = apply_browser_history(msgs, {"mode": "classic", "history_window_mode": "rolling_window"}, eviction_triggered=True)
    assert n == 0 and msgs == snap


def test_compaction_deterministic_state_block_fields_and_idempotence(monkeypatch, tmp_path):
    from hermes_constants import get_hermes_home
    from tools.browser_use_flow_io import flow_dir_for, load_flow, save_flow

    monkeypatch.setattr("tools.browser_session_cloud.browser_section",
                        lambda: {"workflow": {"mode": "visual", "max_requests": 50}})
    home = get_hermes_home()
    fd = flow_dir_for(session_id="sess-hist", task_id="task-h", session="", home=home)
    flow = load_flow(fd)
    flow["key"] = {"session_id": "sess-hist", "task_id": "task-h", "session": ""}
    flow["goal"] = "Fill invoice"
    flow["todo"] = "fill qty"
    flow["frame"] = {"url": "http://127.0.0.1:8000/edit", "css_viewport": [1280, 720],
                     "sha256": "f" * 64, "path": str(fd / "frames" / "f.png"), "model_size": [1024, 576]}
    flow["last_url"] = "http://127.0.0.1:8000/edit"
    flow["pending_goals"] = {"qty": True}
    flow["handoff"] = None
    flow["counters"]["batches_used"] = 3
    save_flow(fd, flow)

    msgs = [{"role": "assistant", "tool_calls": [{"id": "call-123", "function": {"name": "browser_exec"}}]}]
    out = append_compaction_state("Previous summary.", session_id="sess-hist", messages=msgs)
    assert BROWSER_STATE_MARKER in out
    tail = out.split(BROWSER_STATE_MARKER, 1)[1].strip()
    block, _end = json.JSONDecoder().raw_decode(tail)
    assert block["todo"] == "fill qty"
    assert block["frame"]["model_size"] == [1024, 576]
    assert block["frame"]["sha256"] == "f" * 64
    assert "readback_suggested" in block and block["readback_suggested"] == ["qty"]
    assert "budget" in block and isinstance(block["recent"], list) and len(block["recent"]) == 1

    # Deterministic & idempotent on repeated compaction boundaries.
    out2 = append_compaction_state(out, session_id="sess-hist", messages=msgs)
    assert out2 == out and out.count(BROWSER_STATE_MARKER) == 1

    # Classic config never injects browser state block.
    monkeypatch.setattr("tools.browser_session_cloud.browser_section", lambda: {"workflow": {"mode": "classic"}})
    assert append_compaction_state("Plain summary", session_id="sess-hist") == "Plain summary"
