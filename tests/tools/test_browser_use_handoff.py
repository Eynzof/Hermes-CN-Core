"""P2 save=True same-origin handoff, 14+ matrix, and post-handoff freeze semantics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from tests.browser_flow_testkit import VisualEnv, payload_of
from tools.browser_use_flow import confirm_save_handoff
from tools.browser_use_flow_recovery import resume_handoff


def _matrix_kwargs(tmp_path: Path) -> dict:
    p = tmp_path / "frame.png"
    p.write_bytes(b"fake-png-bytes")
    return {
        "save": True, "runtime_visual": True, "status": "completed", "exit_code": 0,
        "report_complete": True, "before_url": "https://portal.example/edit", "after_url": "https://portal.example/view",
        "screenshot_reused": False, "frame_path": str(p), "frame_error": None, "pending_dialogs": [],
    }


@pytest.mark.parametrize("mutate,expected", [
    (lambda k: dict(k), True),
    (lambda k: {**k, "before_url": "http://portal.example:80/edit", "after_url": "http://portal.example/view"}, True),
    (lambda k: {**k, "save": False}, False),
    (lambda k: {**k, "runtime_visual": False}, False),
    (lambda k: {**k, "status": "checkpoint"}, False),
    (lambda k: {**k, "status": "stopped"}, False),
    (lambda k: {**k, "status": "timeout"}, False),
    (lambda k: {**k, "exit_code": 1}, False),
    (lambda k: {**k, "report_complete": False}, False),
    (lambda k: {**k, "before_url": ""}, False),
    (lambda k: {**k, "after_url": ""}, False),
    (lambda k: {**k, "after_url": "https://portal.example/edit"}, False),
    (lambda k: {**k, "after_url": "https://other.example/view"}, False),
    (lambda k: {**k, "before_url": "http://portal.example/edit", "after_url": "https://portal.example/view"}, False),
    (lambda k: {**k, "screenshot_reused": True}, False),
    (lambda k: {**k, "frame_path": str(Path("nonexistent-dir-xyz") / "no-such-file.png")}, False),
    (lambda k: {**k, "frame_error": "decode failed"}, False),
    (lambda k: {**k, "pending_dialogs": [{"id": "d1"}]}, False),
])
def test_handoff_matrix_18_cases(tmp_path, mutate, expected):
    kw = _matrix_kwargs(tmp_path)
    assert confirm_save_handoff(**mutate(kw)) is expected


def _enable_save_redirect(vf, target_url):
    from tests.browser_flow_testkit import read_fake_state
    st = read_fake_state(vf.state_path)
    st["save_on_click"] = True
    st["save_xy"] = [640, 360]  # CSS coords for model (512, 288) when model image 1024x576
    st["save_url"] = target_url
    Path(vf.state_path).write_text(json.dumps(st), encoding="utf-8")


@pytest.fixture
def vf(monkeypatch, tmp_path):
    return VisualEnv(monkeypatch, tmp_path, {"image_edge": 1024}, native=True, real_child=True)


def test_save_handoff_freezes_until_final_report_or_host_resume(vf):
    url_saved = "http://127.0.0.1:8765/saved"
    vf.dispatch({"code": "page.click(10, 10)"})
    assert vf.flow().get("last_url")
    _enable_save_redirect(vf, url_saved)

    p_save = payload_of(vf.dispatch({"code": "page.click(512, 288)", "save": True}))
    rec = p_save["receipt"]
    assert rec["status"] == "completed", p_save
    assert rec.get("handoff") and rec["handoff"]["verification"] == "pending", rec
    fd = vf.flow_dir()
    handoff_doc = json.loads((fd / "handoff.json").read_text(encoding="utf-8"))
    assert handoff_doc["reason"] == "save_transition"
    ver_doc = json.loads((fd / "verification.json").read_text(encoding="utf-8"))
    assert ver_doc["mode"] == "browser_visual" and ver_doc["status"] == "pending"
    flow = vf.flow()
    assert flow["frozen"] is True and flow["freeze_reason"] == "handoff"

    # Freeze blocks even seemingly read-only Python and does not spawn child.
    n_code_files = len(list((fd / "batches").glob("batch-*.code.py")))
    blocked = payload_of(vf.dispatch({"code": "print(page_info())"}))
    assert blocked.get("status") == "blocked" and blocked.get("code") == "frozen_handoff"
    assert blocked.get("commands") == 0
    assert len(list((fd / "batches").glob("batch-*.code.py"))) == n_code_files

    # Pure final_result report allowed and idempotent for handoff.
    before_h = (fd / "handoff.json").read_text(encoding="utf-8")
    fin = payload_of(vf.dispatch({"code": "", "final_result": {"status": "completed", "explanation": "saved"}}))
    assert "error" not in fin
    assert fin["receipt"]["status"] == "completed" and fin["receipt"]["final_result"]["status"] == "completed"
    assert fin["receipt"].get("handoff") == rec["handoff"] or fin["receipt"].get("handoff", {}).get("verification") == "pending"
    assert (fd / "handoff.json").read_text(encoding="utf-8") == before_h

    # Host resume unfreezes and resets save_requested reservation.
    out = resume_handoff(owning_home=str(get_hermes_home()), session_id="sess-1", task_id="task-1")
    assert out["ok"] is True and out["messages"]
    assert vf.flow()["frozen"] is False and vf.flow()["save_requested"] is False
    after = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    assert "error" not in after or "receipt" in after


def test_no_handoff_on_in_place_cross_site_or_text_route(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    # In-place URL unchanged -> no handoff.
    _enable_save_redirect(vf, "http://127.0.0.1:8765/start")
    p1 = payload_of(vf.dispatch({"code": "page.click(512, 288)", "save": True}))
    assert "handoff" not in p1["receipt"] and vf.flow()["frozen"] is False

    # Cross-site redirect -> no handoff.
    _enable_save_redirect(vf, "https://other.example/after")
    p2 = payload_of(vf.dispatch({"code": "page.click(512, 288)", "save": True}))
    assert "handoff" not in p2["receipt"] and vf.flow()["frozen"] is False
    assert not (vf.flow_dir() / "handoff.json").exists()


def test_save_true_on_text_route_records_note_and_never_freezes(monkeypatch, tmp_path):
    vf_text = VisualEnv(monkeypatch, tmp_path, {"image_edge": 1024}, native=False, real_child=True)
    # Ensure handoff.json absent
    p = payload_of(vf_text.dispatch({"code": "page.click(10, 10)", "save": True}))
    assert p["receipt"].get("save_note") == "handoff unavailable without runtime visual frame; save flag recorded only"
    assert vf_text.flow()["frozen"] is False
    assert not (vf_text.flow_dir() / "handoff.json").exists()
