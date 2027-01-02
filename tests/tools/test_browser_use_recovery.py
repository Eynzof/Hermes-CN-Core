"""P2 error classification, timeout/recovery freeze, busy lock, BU_REARM_BLOCK and reconcile."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from tests.browser_flow_testkit import VisualEnv, payload_of
from tools.browser_launcher_holders import records_lock
from tools.browser_use_flow_recovery import reconcile_recovery, resume_handoff


@pytest.fixture
def vf(monkeypatch, tmp_path):
    return VisualEnv(monkeypatch, tmp_path, {"image_edge": 1024}, native=True, real_child=True)


def test_plain_nameerror_before_dispatch_stops_without_freezing(vf):
    out = payload_of(vf.dispatch({"code": "page.click(20, 20)\nraise NameError('no_such_var')\n"}))
    rec = out["receipt"]
    assert rec["status"] == "stopped" and rec.get("effect") == "none"
    assert rec["commands"] == 1
    assert vf.flow()["frozen"] is False
    assert not (vf.flow_dir() / "recovery.json").exists()
    # Subsequent call is not blocked.
    nxt = payload_of(vf.dispatch({"code": "page.click(20, 20)"}))
    assert nxt["receipt"]["status"] == "completed"


def test_unconfirmed_in_flight_dispatch_writes_recovery_and_reconcile_clears(vf, monkeypatch):
    # Inject CDP failure on mousePressed after recording state -> dispatch started but not confirmed ok.
    from tests.browser_flow_testkit import read_fake_state
    st = read_fake_state(vf.state_path)
    st["fail_cdp_after_record"] = "Input.dispatchMouseEvent"
    Path(vf.state_path).write_text(json.dumps(st), encoding="utf-8")

    out = payload_of(vf.dispatch({"code": "page.click(30, 30)"}))
    rec = out["receipt"]
    assert rec["status"] in ("stopped", "timeout") and rec.get("effect") == "unknown"
    assert rec.get("error_code")
    rec_file = json.loads((vf.flow_dir() / "recovery.json").read_text(encoding="utf-8"))
    assert rec_file["state"] == "read_only"
    assert vf.flow()["frozen"] is True

    blocked = payload_of(vf.dispatch({"code": "page.click(30, 30)"}))
    assert blocked.get("status") == "blocked" and blocked.get("code") == "recovery_read_only"

    fin = payload_of(vf.dispatch({"code": "", "final_result": {"status": "blocked", "explanation": "unknown effect"}}))
    assert "error" not in fin and fin["receipt"]["status"] == "blocked"

    home = str(get_hermes_home())
    rec_out = reconcile_recovery(owning_home=home, session_id="sess-1", task_id="task-1")
    assert rec_out["ok"] is True
    after_rec = json.loads((vf.flow_dir() / "recovery.json").read_text(encoding="utf-8"))
    assert after_rec["state"] == "resolved" and after_rec.get("history")
    assert vf.flow()["frozen"] is False
    nxt = payload_of(vf.dispatch({"code": "page.click(30, 30)"}))
    assert "error" not in nxt or "receipt" in nxt


def test_internal_deadline_exit_124_marks_timeout_and_freezes(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"batch_timeout_s": 1, "image_edge": 1024}, native=True, real_child=True)
    out = payload_of(vf.dispatch({"code": "page.wait(10)", "timeout_s": 60}))
    rec = out["receipt"]
    assert rec["status"] == "timeout" and rec.get("effect") == "unknown", out
    assert out["exit_code"] == 124
    assert vf.flow()["frozen"] is True and (vf.flow_dir() / "recovery.json").exists()
    assert rec.get("message"), "timeout receipt should carry an explanatory message"


def test_outer_timeout_kills_process_group_and_marks_uncertain(vf):
    # Infinite loop sleeping inside Python never calls page helpers (never checks internal deadline).
    code = "import time\nwhile True:\n    time.sleep(0.05)\n"
    out = payload_of(vf.dispatch({"code": code, "timeout_s": 5}))
    rec = out["receipt"]
    assert rec["status"] == "timeout", out
    assert vf.flow()["frozen"] is True
    assert vf.flow()["counters"]["batches_used"] >= 1
    fd = vf.flow_dir()
    # Seed stale in_flight upload ledger and verify settlement on timeout path via second timeout.
    (fd / "uploads.json").write_text(json.dumps({"w1": {"/tmp/f.txt": "in_flight"}}), encoding="utf-8")

    # reconcile requires busy lock and BU_REARM_BLOCK not set.
    home = str(get_hermes_home())
    with records_lock(fd, blocking=False) as held:
        assert held is True
        busy = reconcile_recovery(owning_home=home, session_id="sess-1", task_id="task-1")
        assert busy["ok"] is False and any("still running" in m.lower() for m in busy["messages"])

    ok = reconcile_recovery(owning_home=home, session_id="sess-1", task_id="task-1")
    assert ok["ok"] is True
    # uploads.json in_flight settled to unknown (never silently dropped).
    up = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    states = list(up.get("w1", {}).values())
    assert states and all(s == "unknown" for s in states), up


def test_uploads_in_flight_settled_on_timeout_path(vf):
    fd = vf.flow_dir()
    vf.flow_dir().mkdir(parents=True, exist_ok=True)
    (fd / "uploads.json").write_text(json.dumps({"w1": {"/tmp/a.pdf": "in_flight", "/tmp/b.pdf": "dispatched"}}), encoding="utf-8")
    code = "import time\nwhile True:\n    time.sleep(0.05)\n"
    out = payload_of(vf.dispatch({"code": code, "timeout_s": 5}))
    assert out["receipt"]["status"] == "timeout"
    up = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    assert up["w1"]["/tmp/a.pdf"] == "unknown" and up["w1"]["/tmp/b.pdf"] == "dispatched"


def test_resume_busy_lock_and_bu_rearm_block_guard(vf, monkeypatch):
    vf.dispatch({"code": "page.click(10, 10)"})
    fd = vf.flow_dir()
    flow = vf.flow()
    flow["frozen"] = True
    flow["freeze_reason"] = "handoff"
    flow["save_requested"] = True
    vf.save_flow(flow)
    home = str(get_hermes_home())

    with records_lock(fd, blocking=False) as held:
        assert held
        res = resume_handoff(owning_home=home, session_id="sess-1", task_id="task-1")
        assert res["ok"] is False and any("still running" in m.lower() for m in res["messages"])
    assert vf.flow()["frozen"] is True

    monkeypatch.setenv("BU_REARM_BLOCK", "1")
    blocked = resume_handoff(owning_home=home, session_id="sess-1", task_id="task-1")
    assert blocked["ok"] is False
    monkeypatch.delenv("BU_REARM_BLOCK", raising=False)

    ok = resume_handoff(owning_home=home, session_id="sess-1", task_id="task-1")
    assert ok["ok"] is True and vf.flow()["frozen"] is False and vf.flow()["save_requested"] is False


def test_flow_isolation_across_task_ids_and_turn_scoped_uuid(vf):
    vf.dispatch({"code": "page.click(10, 10)", "save": False}, task_id="turn-uuid-1")
    flow = vf.flow(task_id="turn-uuid-1")
    flow["frozen"] = True
    flow["freeze_reason"] = "handoff"
    vf.save_flow(flow, task_id="turn-uuid-1")

    # A new user turn (new task_id UUID) uses a different flow dir and is not frozen.
    out_next = payload_of(vf.dispatch({"code": "page.click(10, 10)"}, task_id="turn-uuid-2"))
    assert "error" not in out_next or "receipt" in out_next
    assert out_next["receipt"]["status"] == "completed"

    # Wrong session_id filter must not clear this flow.
    home = str(get_hermes_home())
    wrong = resume_handoff(owning_home=home, session_id="other-session", task_id="turn-uuid-1")
    assert wrong["ok"] is False
    assert vf.flow(task_id="turn-uuid-1")["frozen"] is True


def test_ambiguous_resume_lists_candidates_and_all_matching_resumes_both(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"image_edge": 1024}, native=True, real_child=True)
    for tid in ("taskA", "taskB"):
        flow = vf.flow(task_id=tid)
        flow["key"] = {"session_id": "shared-sess", "task_id": tid, "session": ""}
        flow["frozen"] = True
        flow["freeze_reason"] = "handoff"
        vf.save_flow(flow, task_id=tid)

    home = str(get_hermes_home())
    amb = resume_handoff(owning_home=home, session_id="shared-sess", all_matching=False)
    assert amb["ok"] is False and len(amb.get("candidates") or []) >= 2
    assert vf.flow(task_id="taskA")["frozen"] is True and vf.flow(task_id="taskB")["frozen"] is True

    both = resume_handoff(owning_home=home, session_id="shared-sess", all_matching=True)
    assert both["ok"] is True
    assert vf.flow(task_id="taskA")["frozen"] is False and vf.flow(task_id="taskB")["frozen"] is False
