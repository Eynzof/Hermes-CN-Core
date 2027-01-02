"""P1 visual flow: readback, goals, completion gate, budget, progress, gate verbs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.browser_flow_testkit import VisualEnv, payload_of, read_fake_state, write_fake_state
from tools.browser_use_flow import readback_key
from tools.registry import registry


@pytest.fixture
def vf(monkeypatch, tmp_path):
    return VisualEnv(monkeypatch, tmp_path, {"image_edge": 1024}, native=True, real_child=True)


def test_classic_default_has_no_receipt_and_byte_identical_result_keys(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import tools.browser_use_cli as bu
    # mode omitted -> classic; use real classic subprocess runner mocked at Popen boundary
    monkeypatch.setattr(bu, "_read_browser_cfg", dict)
    monkeypatch.setattr(bu, "_find_cli", lambda: ["python", "-m", "browser_harness.run"])
    monkeypatch.setattr(bu, "_attach_vault_supervisor", lambda env, task_id: None)
    monkeypatch.setattr(bu, "_record_driven_tab", lambda env, task_id: None)
    monkeypatch.setattr(bu, "_own_harness_daemon", lambda env: False)
    monkeypatch.setattr(bu, "_route_exec_current", lambda env, *a, **k: (dict(env), None, False, 1))
    monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: False)
    monkeypatch.setattr(bu, "_run_cli_killing_process_group",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout="ok printed\n", stderr=""))
    out = json.loads(registry.dispatch("browser_exec", {"code": "print('ok')"}, task_id="c1", session_id="cs1"))
    assert out["success"] is True and out["exit_code"] == 0
    assert "receipt" not in out
    assert "receipt" not in json.dumps(out)
    ov = bu._dynamic_schema_overrides()
    assert "parameters" not in ov and "WORKFLOW" not in ov["description"]


def test_tool_readback_without_prior_frame_rejected_pre_spawn(vf):
    n_spawn_before = len(list(vf.flow_dir().glob("batches/batch-*.code.py"))) if vf.flow_dir().exists() else 0
    res = payload_of(vf.dispatch({"code": "page.click(10, 10)", "readback": {"qty": "180"}}))
    assert res.get("code") == "readback_no_prior_frame" and res.get("status") == "rejected" and res.get("commands") == 0
    vf.flow_dir().mkdir(parents=True, exist_ok=True)
    after = list(vf.flow_dir().glob("batches/batch-*.code.py"))
    assert len(after) == n_spawn_before, "readback without prior frame must not spawn child"


def test_visual_frame_once_encoding_and_prior_frame_readback_binding(vf, monkeypatch):
    resize_calls = []
    monkeypatch.setattr("tools.vision_tools._resize_image_for_vision",
                        lambda *a, **k: resize_calls.append(1) or "data:image/jpeg;base64,x")
    r1 = vf.dispatch({"code": "page.click(100, 100)", "goal": "First batch"})
    assert isinstance(r1, dict) and r1.get("_multimodal") is True, f"expected visual multimodal frame: {str(r1)[:300]}"
    p1 = payload_of(r1)
    rec1 = p1["receipt"]
    assert rec1["status"] == "completed"
    assert rec1["image"]["model_size"] == [1024, 576]
    assert rec1["image"]["original_size"] == [1280, 720]
    assert rec1["image"]["coordinate_mode"] == "model"
    assert resize_calls == [], "visual path must not call _resize_image_for_vision"
    # Model image in envelope has exact model_size pixels
    import base64, io
    from PIL import Image
    img_url = next(x for x in r1["content"] if x["type"] == "image_url")["image_url"]["url"]
    embedded = base64.b64decode(img_url.split(",", 1)[1])
    assert list(Image.open(io.BytesIO(embedded)).size) == rec1["image"]["model_size"]

    # Click projected: model (512, 288) on 1024x576 -> CSS (640, 360)
    vf.dispatch({"code": "page.click(512, 288)"})
    st = read_fake_state(vf.state_path)
    assert any(abs(x - 640) < 1 and abs(y - 360) < 1 for x, y in st["clicks_css"]), st["clicks_css"]

    # Tool readback binds to prior frame sha and consumes goals
    flow_before = vf.flow()
    prev_sha = flow_before["frame"]["sha256"]
    r2 = payload_of(vf.dispatch({"code": "page.clear_and_type(512, 288, 'Alice')", "readback": {"prev_field": "1"}, "goal": "Fill name"}))
    assert r2["receipt"]["status"] == "completed"
    entries = json.loads((vf.flow_dir() / "readbacks.json").read_text(encoding="utf-8"))
    assert any(e["frame_sha256"] == prev_sha and e["values"].get("prev_field") == "1" for e in entries)
    # Non-temporary typed input registered goal -> suggested reminder
    assert "Fill name" in r2["receipt"].get("readback_suggested", []) or "Fill name" in vf.flow()["pending_goals"]


def test_page_readback_cannot_self_prove_after_action_but_zero_action_accepted(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    rb_before = json.loads((vf.flow_dir() / "readbacks.json").read_text(encoding="utf-8")) if (vf.flow_dir() / "readbacks.json").exists() else []
    n_before = len(rb_before)

    vf.dispatch({"code": "page.click(10, 10)\nr = page.readback({'qty': '5'})\npage.log({'accepted': r['accepted'], 'reason': r.get('reason')})\n"})
    batch_files = sorted((vf.flow_dir() / "batches").glob("batch-[0-9][0-9][0-9][0-9].json"), key=lambda p: p.name)
    report = json.loads(batch_files[-1].read_text(encoding="utf-8"))
    assert report["early_readbacks"] == 1
    assert report["log"][-1] == {"accepted": False, "reason": "readback_after_action"}
    rb_after = json.loads((vf.flow_dir() / "readbacks.json").read_text(encoding="utf-8"))
    assert len(rb_after) == n_before

    # Zero-action page.readback batch: accepted and bound to previous frame.
    out2 = vf.dispatch({"code": "page.readback({'qty': '5'})\n"})
    assert payload_of(out2).get("success") is not False
    rb_after2 = json.loads((vf.flow_dir() / "readbacks.json").read_text(encoding="utf-8"))
    assert len(rb_after2) == n_before + 1
    assert rb_after2[-1]["values"]["qty"] == "5"


def test_temporary_input_produces_no_goal_reminder_and_counter_confirmation(vf):
    vf.dispatch({"code": "page.click(10, 10)"})  # get initial frame
    r_temp = payload_of(vf.dispatch({"code": "page.type_text('filter-me', temporary=True)", "goal": "Search filter"}))
    assert "Search filter" not in r_temp["receipt"].get("readback_suggested", [])
    assert "Search filter" not in vf.flow().get("pending_goals", {})

    r_norm = payload_of(vf.dispatch({"code": "page.type_text('180', clear=True)", "goal": "Qty total"}))
    assert "Qty total" in r_norm["receipt"].get("readback_suggested", [])


def test_readback_key_decimal_rules():
    assert readback_key("180") == readback_key("180.00")
    assert readback_key("1,234.50") == readback_key("1234.5")
    assert readback_key("00180") == "00180"
    assert readback_key("20%") == "20%"
    assert readback_key("12 kg") == "12 kg"
    assert readback_key("1e3") == "1e3"
    assert readback_key(" -2.50 ") == readback_key("-2.5")


def test_two_identical_strings_cannot_confirm_two_goals_from_one_value(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    flow["pending_goals"] = {"gA": True, "gB": True}
    flow["unobserved_text"] = {"gA": ["2"], "gB": ["2"]}
    vf.save_flow(flow)
    vf.dispatch({"code": "", "readback": {"other_label": "2"}})
    after = vf.flow()
    assert len(after["pending_goals"]) == 1, "one read value must not confirm two separate '2' goals"
    # Label hit confirms remaining goal directly
    vf.dispatch({"code": "", "readback": {"gB": "confirmed-label"}})
    assert "gB" not in vf.flow()["pending_goals"]


def test_pure_click_goal_only_confirmed_by_label(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    vf.dispatch({"code": "page.click(10, 10)", "goal": "Toggle switch"})
    assert "Toggle switch" in vf.flow()["pending_goals"]
    vf.dispatch({"code": "", "readback": {"some_other": "x"}})
    assert "Toggle switch" in vf.flow()["pending_goals"]
    vf.dispatch({"code": "", "readback": {"Toggle switch": "on"}})
    assert "Toggle switch" not in vf.flow()["pending_goals"]


def test_reminder_mutual_exclusion_and_truncation(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    flow["required_cells"] = [f"r1.c{i}" for i in range(35)]
    flow["pending_goals"] = {f"g{i}": True for i in range(5)}
    vf.save_flow(flow)
    res = payload_of(vf.dispatch({"code": "", "readback": {"unrelated": "x"}}))
    rec = res["receipt"]
    assert "readback_suggested" not in rec
    assert len(rec["readback_required"]) == 32 and rec["pending_count"] == 35

    flow = vf.flow()
    flow["required_cells"] = []
    flow["pending_goals"] = {f"g{i}": True for i in range(5)}
    vf.save_flow(flow)
    rec2 = payload_of(vf.dispatch({"code": "", "readback": {"unrelated": "x"}}))["receipt"]
    assert "readback_required" not in rec2
    assert len(rec2["readback_suggested"]) == 3 and rec2["pending_count"] == 5


def test_completion_gate_readback_required_loop_and_ctx_untrusted(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    flow["required_cells"] = ["r1.qty"]
    vf.save_flow(flow)

    spawns_before = len(list((vf.flow_dir() / "batches").glob("batch-*.code.py")))
    refused = payload_of(vf.dispatch({"code": "", "final_result": {"status": "completed"}}))
    assert refused.get("code") == "readback_required" and refused.get("status") == "rejected"
    assert refused.get("commands") == 0 and "readback_required" in refused

    # Model writes ctx last_attempt -> still refused.
    vf.dispatch({"code": "page.ctx['last_attempt'] = True\n"})
    refused2 = payload_of(vf.dispatch({"code": "", "final_result": {"status": "completed"}}))
    assert refused2.get("code") == "readback_required"

    # Pure readback with code="" (no final_result) registers without spawning child.
    n_code_files = len(list((vf.flow_dir() / "batches").glob("batch-*.code.py")))
    pure_rb = payload_of(vf.dispatch({"code": "", "readback": {"r1.qty": "180"}}))
    assert "error" not in pure_rb and pure_rb["receipt"]["status"] == "checkpoint"
    assert pure_rb["receipt"]["commands"] == 0
    assert len(list((vf.flow_dir() / "batches").glob("batch-*.code.py"))) == n_code_files
    assert spawns_before >= 0

    # Combined last-readback + final_result also works in one call on another cell
    flow = vf.flow()
    flow["required_cells"] = ["r1.qty", "r1.total"]
    vf.save_flow(flow)
    combined = payload_of(vf.dispatch({"code": "", "readback": {"r1.total": "360"}, "final_result": {"status": "completed"}}))
    # r1.qty was already in readback ledger from previous step -> completes
    assert combined["receipt"]["status"] == "completed", combined
    assert combined["receipt"]["final_result"]["status"] == "completed"


def test_final_result_with_code_rejected_and_partial_allowed_with_missing_required(vf):
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    flow["required_cells"] = ["r1.qty"]
    vf.save_flow(flow)
    bad = payload_of(vf.dispatch({"code": "page.click(10, 10)", "final_result": {"status": "completed"}}))
    assert bad.get("code") == "final_result_with_code" and bad.get("commands") == 0
    assert "error" in bad

    partial = payload_of(vf.dispatch({"code": "", "final_result": {"status": "partial", "explanation": "missing qty"}}))
    assert partial["receipt"]["status"] == "partial"
    assert partial["receipt"]["final_result"]["status"] == "partial"
    assert partial["receipt"].get("readback_required") == ["r1.qty"]

    bad_extra = payload_of(vf.dispatch({"code": "", "final_result": {"status": "blocked", "extra_key": 1}}))
    assert "error" in bad_extra


def test_budget_exhaustion_blocks_non_final_and_degrades_completed_to_partial(vf):
    vf.box["wf"]["max_requests"] = 2
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    flow["required_cells"] = ["r1.qty"]
    vf.save_flow(flow)
    vf.dispatch({"code": "page.click(10, 10)"})
    assert vf.flow()["counters"]["batches_used"] >= 2

    res = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    assert res.get("code") == "budget_exhausted" and res.get("status") == "rejected" and res.get("commands") == 0

    fin = payload_of(vf.dispatch({"code": "", "final_result": {"status": "completed"}}))
    assert "error" not in fin
    assert fin["receipt"]["status"] == "partial"
    assert fin["receipt"]["final_result"]["status"] == "partial"


def test_receipt_budget_and_page_budget_always_have_requests_left_when_limit_set(vf):
    vf.box["wf"]["max_requests"] = 150
    # Silence period for receipt (used=0 -> remaining 150 > threshold -> closeout_budget {}), but page.budget() has both keys.
    out = vf.dispatch({"code": "page.click(50, 50)\npage.log(page.budget())\n"})
    p = payload_of(out)
    assert "budget" not in p["receipt"]
    bf = max((vf.flow_dir() / "batches").glob("batch-[0-9][0-9][0-9][0-9].json"), key=lambda x: x.name)
    report = json.loads(bf.read_text(encoding="utf-8"))
    logged = report["log"][0]
    assert logged["requests"] == 1 and "requests_left" in logged and "reserved" in logged


def test_caught_refused_summarized_in_receipt_without_stopping_program(vf):
    out = payload_of(vf.dispatch({"code": "try:\n    page.click(-99, 10)\nexcept page.Refused as e:\n    page.log({'caught': e.code})\npage.click(20, 20)\n"}))
    rec = out["receipt"]
    assert rec["status"] == "completed" and rec["commands"] == 1
    assert rec.get("refusals") and "invalid_args" in rec["refusals"]


def test_first_batch_viewport_pin_and_reuse_on_zero_action_batch(vf):
    out1 = vf.dispatch({"code": "print(page_info())"})
    p1 = payload_of(out1)
    # print(page_info()) has 0 page commands and fresh frame captured on first batch
    assert p1["receipt"]["status"] == "completed"
    flow1 = vf.flow()
    assert flow1.get("frame") and flow1["frame"]["model_size"] == [1024, 576]

    out2 = payload_of(vf.dispatch({"code": "x = 1\nprint('no action')\n"}))
    assert out2["receipt"]["screenshot_reused"] is True
    assert out2["receipt"]["commands"] == 0
