"""Closeout budget formula, save reservation boundaries, progress & hard closeout repeat refusal."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.browser_flow_testkit import VisualEnv, payload_of, read_fake_state
from tools.browser_use_flow_budget import (
    PROGRESS_CYCLE_HINT, PROGRESS_REVIEW_HINT, PROGRESS_SAME_PROGRAM_HINT,
    closeout_budget,
)


def test_closeout_budget_formula_and_reserved_invariant():
    assert closeout_budget(150, 10, False) == {}  # silence period
    cadence = closeout_budget(150, 50, False)
    assert cadence["requests_left"] == 100 and cadence["reserved"] == 3
    assert cadence["hint"] == "Batch aligned text rows before scrolling. Allow requests for pickers and requested save."

    save_b = closeout_budget(150, 130, True)
    assert save_b["requests_left"] == 20 and save_b["reserved"] == 3
    assert save_b["hint"].startswith("Finish required inputs before saving.")

    close_b = closeout_budget(150, 149, False)
    assert close_b == {
        "requests_left": 1, "reserved": 1,
        "hint": "Close out now. Use save=True only if requested and ready, otherwise report final_result honestly.",
    }
    near_b = closeout_budget(150, 140, False)
    assert near_b["hint"] == "Finish required edits and skip repeated checks. Reserve the last requests for requested save and final_result."

    assert closeout_budget(150, 150, False) == {}
    assert closeout_budget(0, 0, False) == {}

    for limit in (30, 59, 60, 100, 150):
        for save_req in (False, True):
            for used in range(limit + 1):
                b = closeout_budget(limit, used, save_req)
                if b:
                    assert 0 < b["requests_left"] <= limit - used
                    assert 0 < b["reserved"] <= b["requests_left"]
                    assert isinstance(b["hint"], str) and b["hint"]


@pytest.fixture
def vf_budget(monkeypatch, tmp_path):
    return VisualEnv(monkeypatch, tmp_path, {"max_requests": 150, "image_edge": 1024}, native=True, real_child=True)


def test_save_reserve_exact_boundaries_147_148_149_and_sticky(vf_budget):
    vf = vf_budget
    # Establish a frame first (uses batches_used=1).
    vf.dispatch({"code": "page.click(10, 10)", "save_requested": True})
    assert vf.flow()["save_requested"] is True

    # Sticky OR: passing False cannot clear save_requested.
    flow = vf.flow()
    flow["counters"]["batches_used"] = 147
    vf.save_flow(flow)
    vf.dispatch({"code": "page.click(10, 10)", "save_requested": False})
    assert vf.flow()["save_requested"] is True
    assert vf.flow()["counters"]["batches_used"] == 148  # used=147 non-save ALLOWED

    # used=148 non-save REFUSED; batches_used unchanged.
    before_spawn = len(list((vf.flow_dir() / "batches").glob("batch-*.code.py")))
    r148 = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    assert r148.get("code") == "save_reserved" and r148.get("status") == "rejected" and r148.get("commands") == 0
    assert r148.get("budget", {}).get("requests_left") == 2
    assert len(list((vf.flow_dir() / "batches").glob("batch-*.code.py"))) == before_spawn
    assert vf.flow()["counters"]["batches_used"] == 148

    # used=148 save=True ALLOWED.
    s_save = vf.dispatch({"code": "page.click(10, 10)", "save": True})
    assert "error" not in payload_of(s_save) or payload_of(s_save).get("receipt")
    assert vf.flow()["counters"]["batches_used"] == 149

    # used=149 non-save refused; code="" readback and final_result NOT blocked by save_reserved.
    r149 = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    assert r149.get("code") == "save_reserved" and r149.get("commands") == 0
    rb = payload_of(vf.dispatch({"code": "", "readback": {"a": "1"}}))
    assert "error" not in rb and rb["receipt"]["status"] == "checkpoint"
    fin = payload_of(vf.dispatch({"code": "", "final_result": {"status": "partial"}}))
    assert "error" not in fin and fin["receipt"]["status"] == "partial"


def test_repeated_in_closeout_third_time_refused_pre_spawn(vf_budget):
    vf = vf_budget
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    # limit=150: reserve = min(3, max(1, 150//20)) = 3 -> used=147 gives requests_left == reserved == 3
    flow["counters"]["batches_used"] = 147
    flow["save_requested"] = False
    code = "page.click(33, 44)"
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    pix = flow["frame"]["pixel_sha256"]
    flow["recent_pairs"] = [[code_hash, pix], [code_hash, pix]]
    vf.save_flow(flow)
    n_files = len(list((vf.flow_dir() / "batches").glob("batch-*.code.py")))

    out = vf.dispatch({"code": code})
    assert isinstance(out, str), "pre-dispatch refusal must not attach an image"
    p = payload_of(out)
    assert p.get("code") == "repeated_in_closeout" and p.get("status") == "rejected" and p.get("commands") == 0
    assert p.get("budget", {}).get("requests_left") == p.get("budget", {}).get("reserved")
    assert vf.flow()["counters"]["batches_used"] == 147
    assert len(list((vf.flow_dir() / "batches").glob("batch-*.code.py"))) == n_files


def test_progress_stall_cycle_and_review_hints(vf_budget):
    vf = vf_budget
    # Identical program & unchanged view -> repeated hint by 3rd run, stalled hint on 4th click-only batch.
    hints = []
    for _ in range(4):
        r = payload_of(vf.dispatch({"code": "page.click(11, 11)"}))
        prog = r["receipt"].get("progress", {})
        if prog.get("hint"):
            hints.append(prog["hint"])
    assert PROGRESS_SAME_PROGRAM_HINT in hints, hints

    # Cycle: alternate view pixel hashes via state bg changes to revisit a view >=3 times.
    # Drive two distinct bg values with clicks that change view -> cycle hint triggers on >=3 occurrences.
    st = read_fake_state(vf.state_path)
    # Force pixel changes by marker on clicks through state mutation helper
    st["bg_step"] = 50
    Path(vf.state_path).write_text(json.dumps(st), encoding="utf-8")
    saw_hint = False
    for i in range(6):
        st = read_fake_state(vf.state_path)
        st["bg"] = [40, 80, 140] if i % 2 == 0 else [200, 60, 60]
        st["bg_step"] = 0
        Path(vf.state_path).write_text(json.dumps(st), encoding="utf-8")
        r = payload_of(vf.dispatch({"code": "page.click(12, 12)"}))
        prog = r["receipt"].get("progress", {})
        if prog.get("cycle") or prog.get("hint") == PROGRESS_CYCLE_HINT:
            saw_hint = True
    assert saw_hint, "repeated view cycle hint expected within alternating frames"


def test_require_final_result_hint_only_when_enabled(monkeypatch, tmp_path):
    vf_on = VisualEnv(monkeypatch, tmp_path, {"require_final_result": True}, native=True, real_child=True)
    out_on = payload_of(vf_on.dispatch({"code": "page.click(10, 10)"}))
    assert "final_result_hint" in out_on["receipt"]
    # Hint is non-blocking: program still executed normally.
    assert out_on["receipt"]["status"] == "completed"


def test_progress_hint_constants_exact():
    assert PROGRESS_SAME_PROGRAM_HINT == "Same program, unchanged view. Do not replay it unchanged; inspect the page or choose a different action."
    assert PROGRESS_CYCLE_HINT == "Repeated view. Check visible values in the current screenshot and change strategy instead of cycling."
    assert PROGRESS_REVIEW_HINT == "Reuse values already verified from earlier screenshots and finish remaining fields; avoid re-checking confirmed values."
