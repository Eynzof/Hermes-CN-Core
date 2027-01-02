"""Real Chromium E2E for P2 handoff and P3 guards/uploads (no model API)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from tests.browser_e2e_fixture import make_visual_e2e, model_xy, payload_of_e2e
from tools.browser_use_guard import wrap_guard_bypass_expr


@pytest.fixture
def e2e(monkeypatch):
    with make_visual_e2e(monkeypatch) as env:
        yield env


def _last_batch_report(flow_dir: Path) -> dict:
    files = list((flow_dir / "batches").glob("batch-[0-9][0-9][0-9][0-9].json"))
    newest = max(files, key=lambda p: p.name)
    return json.loads(newest.read_text(encoding="utf-8-sig"))


def _flow_dir_from(receipt: dict) -> Path:
    return Path(receipt["image"]["path"]).parent.parent


def test_real_handoff_on_saved_transition_freezes_and_rpc_resume_unfreezes(e2e):
    e2e.configure()
    p1, _env1 = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/page1')"}))
    mx, my = model_xy(p1["receipt"], 640, 585)  # #save-btn center CSS (640, 585)

    code = f"# Save and navigate\npage.click({mx:.2f}, {my:.2f})\nwait_for_load()\npage.wait(0.3)\n"
    ps, _ = payload_of_e2e(e2e.call({"code": code, "save": True}))
    rec = ps["receipt"]
    assert rec["status"] == "completed" and rec.get("handoff"), ps
    assert rec["handoff"]["after_url"].endswith("/saved"), rec

    fd = _flow_dir_from(rec)
    assert (fd / "handoff.json").is_file()
    ver = json.loads((fd / "verification.json").read_text(encoding="utf-8"))
    assert ver["mode"] == "browser_visual" and ver["status"] == "pending"

    blocked, _ = payload_of_e2e(e2e.call({"code": "print('try to edit again')"}))
    assert blocked.get("status") == "blocked" and blocked.get("code") == "frozen_handoff"

    from tui_gateway import server
    flow_key = json.loads((fd / "flow.json").read_text(encoding="utf-8"))["key"]
    rpc = server.handle_request({
        "id": "h1", "method": "browser.manage",
        "params": {"action": "resume", "task_id": flow_key["task_id"], "session_id": flow_key["session_id"]},
    })
    assert "result" in rpc, rpc
    assert json.loads((fd / "flow.json").read_text(encoding="utf-8"))["frozen"] is False


def test_real_forbidden_label_guard_prevents_click_and_prefilled_guard(e2e):
    e2e.configure({"guard": {"forbidden_labels": ["提交"], "preserve_prefilled": True}})

    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/page1')"}))
    fd = _flow_dir_from(p1["receipt"])
    rep1 = _last_batch_report(fd)
    assert rep1.get("guard_injected") is True

    # Forbidden button click: event preventDefault'd -> page handler never runs, host reports refusal.
    mx_sub, my_sub = model_xy(p1["receipt"], 860, 355)  # #submit-btn center CSS (860, 355)
    p2, _ = payload_of_e2e(e2e.call({"code": f"# Click forbidden submit\npage.click({mx_sub:.2f}, {my_sub:.2f})"}))
    rec2 = p2["receipt"]
    assert rec2.get("error_code") == "host_policy_refused", p2
    assert rec2["status"] == "rejected" and rec2["commands"] == 0
    events = e2e.state.snapshot()
    assert not [r for r in events if r.get("kind") == "forbidden_click"], "forbidden button handler still fired on server!"

    # Prefilled control protected: typing replacement must NOT change its value to NEW_VALUE.
    mx_pf, my_pf = model_xy(p1["receipt"], 200, 134)
    _p3, _e3 = payload_of_e2e(e2e.call({"code": f"# Replace prefilled\npage.clear_and_type({mx_pf:.2f}, {my_pf:.2f}, 'NEW_VALUE')"}))
    p_val, _ = payload_of_e2e(e2e.call({"code": "page.log(js('document.getElementById(\"prefilled\").value'))"}))
    assert "receipt" in p_val
    rep_pf = _last_batch_report(fd)
    assert rep_pf["log"][-1] == "ORIGINAL_VALUE", f"prefilled value changed despite guard: {rep_pf['log']}"

    # Vault bypass wrapper allows synthetic guard-bypassed write and restores flag afterwards.
    bypass_js = wrap_guard_bypass_expr(
        "(() => { document.getElementById('prefilled').value = 'VAULT_FILLED'; return window.__hermesGuardBypass === true; })()"
    )
    code_bypass = f"res = js({json.dumps(bypass_js)})\npage.log({{'bypass_ok': res}})\n"
    _p4, _e4 = payload_of_e2e(e2e.call({"code": code_bypass}))
    rep_last = _last_batch_report(fd)
    assert rep_last["log"][-1] == {"bypass_ok": True}, rep_last.get("log")
    val2_code = "page.log(js('document.getElementById(\"prefilled\").value'))"
    payload_of_e2e(e2e.call({"code": val2_code}))
    assert _last_batch_report(fd)["log"][-1] == "VAULT_FILLED"


def test_real_upload_ledger_allowlist_unknown_and_single_input(e2e, tmp_path):
    e2e.configure({"upload_ledger": True, "max_upload_mb": 50})
    home = Path(get_hermes_home())
    att = home / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    f1 = att / "doc1.txt"
    f1.write_text("doc one", encoding="utf-8")
    f2 = att / "doc2.txt"
    f2.write_text("doc two", encoding="utf-8")
    outside = tmp_path / "outside_no.txt"
    outside.write_text("outside", encoding="utf-8")

    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/page1')"}))
    rec1 = p1["receipt"]
    fd = _flow_dir_from(rec1)

    mx, my = model_xy(rec1, 250, 490)  # #f1 single-file input CSS center
    up1, _ = payload_of_e2e(e2e.call({"code": f"page.upload({mx:.2f}, {my:.2f}, {[str(f1)]!r}, 'inv-1')"}))
    assert up1["receipt"]["status"] == "completed", up1

    up_bad, _ = payload_of_e2e(e2e.call({"code": f"page.upload({mx:.2f}, {my:.2f}, {[str(outside)]!r}, 'inv-bad')"}))
    assert up_bad["receipt"].get("error_code") == "unapproved_file", up_bad

    # Plan §6.3 #17: only a successful MULTI-file upload to a multiple=false input memorizes single_input;
    # a later multi-file upload to the same control under a fresh work_id is refused before dispatch.
    up_first_multi, _ = payload_of_e2e(e2e.call({"code": f"page.upload({mx:.2f}, {my:.2f}, {[str(f1), str(f2)]!r}, 'inv-m1')"}))
    assert up_first_multi["receipt"]["status"] == "completed", up_first_multi
    up_multi2, _ = payload_of_e2e(e2e.call({"code": f"page.upload({mx:.2f}, {my:.2f}, {[str(f1), str(f2)]!r}, 'inv-m2')"}))
    assert up_multi2["receipt"].get("error_code") == "single_file_input", up_multi2

    from tools.browser_use_flow_io import atomic_write_json, read_json
    up_doc = read_json(fd / "uploads.json", {})
    norm_f2 = os.path.normcase(str(f2.resolve()))
    up_doc.setdefault("inv-u", {})[norm_f2] = "unknown"
    atomic_write_json(fd / "uploads.json", up_doc)

    blocked, _ = payload_of_e2e(e2e.call({"code": f"page.upload({mx:.2f}, {my:.2f}, {[str(f2)]!r}, 'inv-u')"}))
    assert blocked["receipt"].get("error_code") == "upload_effect_unknown", blocked

    from tools.browser_use_flow_recovery import reconcile_recovery
    flow_key = json.loads((fd / "flow.json").read_text(encoding="utf-8"))["key"]
    rec_out = reconcile_recovery(owning_home=str(get_hermes_home()),
                                 session_id=flow_key.get("session_id"), task_id=flow_key.get("task_id"),
                                 clear_upload_work="inv-u")
    assert rec_out["ok"] is True, rec_out

    allowed_after, _ = payload_of_e2e(e2e.call({"code": f"page.upload({mx:.2f}, {my:.2f}, {[str(f2)]!r}, 'inv-u')"}))
    assert allowed_after.get("receipt", {}).get("status") != "rejected", allowed_after
