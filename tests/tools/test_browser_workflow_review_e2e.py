"""Real-browser (system Chrome & Edge) E2E acceptance for hermes_plan.md §6.3 and review bugs.

Uses the real browser_exec handler via registry.dispatch, real browser-harness subprocess,
real loopback PolicyGate, local http.server fixture, and (for dialog tests) real CDPSupervisor.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from tests.browser_e2e_fixture import VisualE2EEnv, make_visual_e2e, model_xy, payload_of_e2e
from tests.waiting import wait_until


@pytest.fixture
def e2e(monkeypatch):
    with make_visual_e2e(monkeypatch) as env:
        yield env


def _read_js_json(e2e, expr: str) -> str:
    p, _ = payload_of_e2e(e2e.call({"code": f"page.log(js({json.dumps(expr)}))"}))
    return p["receipt"]["log"][0]


def test_e2e_prefilled_clear_and_type_never_types_into_previously_focused_field(e2e):
    e2e.configure({"guard": {"forbidden_labels": [], "preserve_prefilled": True}})
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/p1')"}))
    rec1 = p1["receipt"]
    fd = Path(rec1["image"]["path"]).parent.parent

    # Focus #blankfield and type AAA; focus stays in #blankfield.
    bx, by = model_xy(rec1, 200, 214)
    payload_of_e2e(e2e.call({"code": f"page.clear_and_type({bx:.2f}, {by:.2f}, 'AAA')"}))
    assert _read_js_json(e2e, "document.getElementById('blankfield').value") == "AAA"

    # Now try to clear_and_type on protected #prefilled -> must refuse WITHOUT clobbering #blankfield.
    px, py = model_xy(rec1, 200, 134)
    p_block, _ = payload_of_e2e(e2e.call({"code": f"page.clear_and_type({px:.2f}, {py:.2f}, 'LEAKED_TEXT')"}))
    rec_b = p_block["receipt"]
    assert rec_b.get("error_code") == "host_policy_refused" and rec_b.get("effect") == "none", p_block
    assert rec_b["status"] == "rejected" and rec_b["commands"] == 0

    vals = _read_js_json(
        e2e, "JSON.stringify({pf: document.getElementById('prefilled').value, bl: document.getElementById('blankfield').value})")
    parsed = json.loads(vals)
    assert parsed == {"pf": "ORIGINAL_VALUE", "bl": "AAA"}, f"prefilled guard leaked text into another field: {parsed}"
    assert fd.is_dir()


def test_e2e_clear_and_type_empty_string_actually_clears_input(e2e):
    e2e.configure()
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/p1')"}))
    rec1 = p1["receipt"]
    bx, by = model_xy(rec1, 200, 214)
    payload_of_e2e(e2e.call({"code": f"page.clear_and_type({bx:.2f}, {by:.2f}, 'Alice')"}))
    assert _read_js_json(e2e, "document.getElementById('blankfield').value") == "Alice"

    p_clear, _ = payload_of_e2e(e2e.call({"code": f"page.clear_and_type({bx:.2f}, {by:.2f}, '')"}))
    assert p_clear["receipt"]["status"] == "completed", p_clear
    assert _read_js_json(e2e, "document.getElementById('blankfield').value") == ""


def test_e2e_press_control_a_then_type_replaces_focused_text(e2e):
    e2e.configure()
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/p1')"}))
    rec1 = p1["receipt"]
    bx, by = model_xy(rec1, 200, 214)
    payload_of_e2e(e2e.call({"code": f"page.clear_and_type({bx:.2f}, {by:.2f}, 'InitialText')"}))
    assert _read_js_json(e2e, "document.getElementById('blankfield').value") == "InitialText"

    p, _ = payload_of_e2e(e2e.call({"code": "page.press('Control+A')\npage.type_text('Replaced')\n"}))
    assert p["receipt"]["status"] == "completed" and p["receipt"]["commands"] == 2, p
    assert _read_js_json(e2e, "document.getElementById('blankfield').value") == "Replaced"


def test_e2e_upload_via_label_and_missing_input_no_freeze(e2e):
    from hermes_constants import get_hermes_home

    html_body = (
        "<input id='fi' type='file' style='display:none'>"
        "<label id='lbl' for='fi' style='position:absolute;left:100px;top:100px;width:220px;height:50px;background:#ddd'>Pick</label>"
    )
    e2e.configure({"upload_ledger": True})
    payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/label-host')"}))
    expr = "document.body.innerHTML = " + json.dumps(html_body)
    assign_code = f"js({expr!r})\npage.checkpoint()\n"
    p2, _ = payload_of_e2e(e2e.call({"code": assign_code}))
    rec2 = p2["receipt"]

    att = Path(get_hermes_home()) / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    f1 = att / "up_label.txt"
    f1.write_text("hello upload", encoding="utf-8")

    lx, ly = model_xy(rec2, 200, 125)  # center of <label for="fi">
    up, _ = payload_of_e2e(e2e.call({"code": f"page.upload({lx:.2f}, {ly:.2f}, {[str(f1)]!r}, 'wlbl')"}))
    assert up["receipt"]["status"] == "completed" and up["receipt"].get("effect") is None, up
    assert _read_js_json(e2e, "document.getElementById('fi').files.length") == 1
    assert _read_js_json(e2e, "document.getElementById('fi').files[0].name") == "up_label.txt"

    # Upload at non-file area -> clean rejected, effect=none, NO recovery freeze, NO unknown ledger block.
    assert rec2["status"] == "checkpoint"
    nx, ny = model_xy(rec2, 700, 600)
    bad, _ = payload_of_e2e(e2e.call({"code": f"page.upload({nx:.2f}, {ny:.2f}, {[str(f1)]!r}, 'wbad')"}))
    assert bad["receipt"]["status"] == "rejected" and bad["receipt"].get("effect") == "none", bad
    after, _ = payload_of_e2e(e2e.call({"code": "print('still usable')"}))
    assert after["receipt"]["status"] == "completed", after


def test_e2e_navigate_dynamic_private_url_gate_refusal_and_local_success_and_file_scheme(e2e, monkeypatch):
    e2e.configure()
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/start')"}))
    start_url = p1["receipt"]["url"]

    # Dynamic URL string built from pieces (no full URL literal for _code_url_verdict pre-route).
    dyn_code = (
        "parts = ['http', '://', '127.0.0.1', ':' , '" + str(e2e.port) + "', '/private-target']\n"
        "u = ''.join(parts)\n"
        "page.navigate(u)\n"
    )
    # Simulate batch NOT on local sidecar while URL routes locally (private URL) -> gate route_mismatch_private_url.
    import tools.browser_url_policy as bup
    orig_h = bup.hybrid_routes_locally
    monkeypatch.setattr(bup, "hybrid_routes_locally", lambda url: True)
    try:
        p_ref, _ = payload_of_e2e(e2e.call({"code": dyn_code}))
        rec = p_ref["receipt"]
        assert rec["status"] == "rejected" and rec.get("error_code") == "route_mismatch_private_url", p_ref
        assert rec.get("effect") == "none", p_ref
    finally:
        monkeypatch.setattr(bup, "hybrid_routes_locally", orig_h)
    assert "/private-target" not in e2e.state.get_snapshot(), "gate-refused navigate still reached HTTP server"
    assert _read_js_json(e2e, "location.href") == start_url

    # file: scheme refused locally in preamble with unsupported_scheme.
    p_file, _ = payload_of_e2e(e2e.call({"code": "page.navigate('file:///C:/Windows/win.ini')"}))
    assert p_file["receipt"].get("error_code") == "unsupported_scheme", p_file
    assert p_file["receipt"]["status"] == "rejected"

    # Legal local navigation via page.navigate -> Checkpoint and fresh frame.
    p_ok, env_ok = payload_of_e2e(e2e.call({"code": dyn_code}))
    assert p_ok["receipt"]["status"] == "checkpoint" and p_ok["receipt"]["url"].endswith("/private-target"), p_ok
    assert env_ok is not None and "/private-target" in e2e.state.get_snapshot()


def test_e2e_dialog_via_real_host_supervisor_prompt(e2e):
    e2e.configure()
    prompt_page = "window.__ans = 'pending'; setTimeout(() => { window.__ans = prompt('Name?'); }, 50); 'scheduled'"
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/dlg')"}))
    assert p1["receipt"]["status"] == "checkpoint"

    # Trigger prompt via timer so code returns and dialog becomes pending on host supervisor.
    _p2, _ = payload_of_e2e(e2e.call({
        "code": f"page.log(js({json.dumps(prompt_page)}))\npage.wait(0.4)\n"}))
    st_code = "page.log(page.dialog(action='status'))\n"
    ps, _ = payload_of_e2e(e2e.call({"code": st_code}))
    logs = ps["receipt"].get("log") or []
    status_entries = [x for x in logs if isinstance(x, dict) and "pending_dialogs" in x]
    assert status_entries, f"dialog status missing from receipt.log: {ps['receipt']}"
    pend = status_entries[-1]["pending_dialogs"]
    assert pend, f"expected a pending prompt dialog on host supervisor: {status_entries}"
    assert status_entries[-1].get("supervisor_attached") is True, status_entries
    # Scenario 11 exact call form: page.dialog(action="accept", prompt_text="hello")
    pa, _ = payload_of_e2e(e2e.call({"code": "page.dialog(action='accept', prompt_text='hello')\npage.wait(0.2)\n"}))
    assert pa["receipt"]["status"] == "completed", pa
    ans = _read_js_json(e2e, "window.__ans")
    assert ans == "hello", f"prompt dialog not answered via supervisor: {ans}"


def test_e2e_outer_timeout_recovery_and_reconcile_and_nameerror_no_freeze(e2e):
    e2e.configure()
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/t')"}))
    assert p1["receipt"]["status"] == "checkpoint"
    fd = Path(p1["receipt"]["image"]["path"]).parent.parent

    # Pre-dispatch NameError -> stopped, effect=none, NO freeze, next batch still works.
    p_err, _ = payload_of_e2e(e2e.call({"code": "undefined_name_xyz + 1"}))
    assert p_err["receipt"]["status"] == "stopped" and p_err["receipt"].get("effect") == "none", p_err
    assert not (fd / "recovery.json").exists()
    assert ".py:" in p_err["receipt"].get("error_trace", ""), p_err["receipt"]

    # Outer timeout via infinite Python loop (ignores internal deadline); timeout_s clamped >=5s.
    pt, _ = payload_of_e2e(e2e.call({"code": "while True: pass", "timeout_s": 6}))
    rect = pt["receipt"]
    assert rect["status"] == "timeout" and rect.get("effect") == "unknown", pt
    assert rect.get("report_complete") is False or (fd / "recovery.json").is_file()
    assert json.loads((fd / "recovery.json").read_text(encoding="utf-8-sig"))["state"] == "read_only"

    p_blocked, _ = payload_of_e2e(e2e.call({"code": "print(page_info())"}))
    assert p_blocked.get("code") == "recovery_read_only" and p_blocked.get("status") == "blocked", p_blocked

    p_report, _ = payload_of_e2e(e2e.call({"code": "", "final_result": {"status": "partial", "explanation": "timeout"}}))
    assert p_report["receipt"].get("recovery", {}).get("state") == "read_only", p_report

    from tools.browser_use_flow_recovery import reconcile_recovery
    flow_key = json.loads((fd / "flow.json").read_text(encoding="utf-8-sig"))["key"]
    rec = reconcile_recovery(owning_home=str(get_hermes_home()), session_id=flow_key["session_id"],
                             task_id=flow_key["task_id"])
    assert rec["ok"] is True, rec
    p_after, _ = payload_of_e2e(e2e.call({"code": "print('recovered')"}))
    assert p_after["receipt"]["status"] == "completed", p_after


def test_e2e_internal_deadline_exit_124_and_completion_gate_partial_downgrade(e2e):
    e2e.configure({"batch_timeout_s": 3, "max_requests": 0})
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/d')", "timeout_s": 60}))
    assert p1["receipt"]["status"] == "checkpoint"
    fd = Path(p1["receipt"]["image"]["path"]).parent.parent

    p2, _ = payload_of_e2e(e2e.call({"code": "page.wait(10)", "timeout_s": 60}))
    assert p2["exit_code"] == 124 and p2["receipt"]["status"] == "timeout", p2
    assert p2["receipt"].get("effect") == "unknown"

    from tools.browser_use_flow_recovery import reconcile_recovery
    fk = json.loads((fd / "flow.json").read_text(encoding="utf-8-sig"))["key"]
    reconcile_recovery(owning_home=str(get_hermes_home()), session_id=fk["session_id"], task_id=fk["task_id"])

    # Inject required_cells -> completion gate refuses completed, allows after code='' readback (or single combined call).
    flow = json.loads((fd / "flow.json").read_text(encoding="utf-8-sig"))
    flow["required_cells"] = ["r1.qty"]
    (fd / "flow.json").write_text(json.dumps(flow), encoding="utf-8")

    r1, _ = payload_of_e2e(e2e.call({"code": "", "final_result": {"status": "completed"}}))
    assert r1.get("code") == "readback_required" and r1.get("status") == "rejected" and r1.get("commands") == 0, r1

    r2, _ = payload_of_e2e(e2e.call({"code": "", "readback": {"r1.qty": "180"}}))
    assert r2["receipt"]["status"] == "checkpoint" and r2["receipt"]["commands"] == 0, r2

    r3, _ = payload_of_e2e(e2e.call({"code": "", "final_result": {"status": "completed"}}))
    assert r3["receipt"]["status"] == "completed" and r3["receipt"]["final_result"]["status"] == "completed", r3


def test_e2e_budget_exhausted_partial_and_closeout_save_reserve_and_repeated(e2e):
    e2e.configure({"max_requests": 150})
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/b')"}))
    fd = Path(p1["receipt"]["image"]["path"]).parent.parent

    def load_f():
        return json.loads((fd / "flow.json").read_text(encoding="utf-8-sig"))

    def save_f(f):
        (fd / "flow.json").write_text(json.dumps(f), encoding="utf-8")

    f = load_f()
    f["save_requested"] = True
    f["counters"]["batches_used"] = 147
    save_f(f)
    ok147, _ = payload_of_e2e(e2e.call({"code": "x = 1\nprint('ok147')", "save_requested": True}))
    assert ok147["receipt"]["status"] == "completed", ok147

    f = load_f()
    f["counters"]["batches_used"] = 148
    save_f(f)
    r148, _ = payload_of_e2e(e2e.call({"code": "x = 2"}))
    assert r148.get("code") == "save_reserved" and r148.get("status") == "rejected" and r148.get("commands") == 0, r148

    # code='' + final_result never blocked by save_reserved at used=149; budget still available -> readback_required gate.
    f = load_f()
    f["counters"]["batches_used"] = 149
    f["required_cells"] = ["still.unconfirmed"]
    save_f(f)
    fr149, _ = payload_of_e2e(e2e.call({"code": "", "final_result": {"status": "completed"}}))
    assert fr149.get("code") == "readback_required" and fr149.get("status") == "rejected", fr149

    # At used >= limit (budget exhausted) final_result(completed) degrades to partial with missing labels.
    f = load_f()
    f["counters"]["batches_used"] = 150
    save_f(f)
    fr, _ = payload_of_e2e(e2e.call({"code": "", "final_result": {"status": "completed"}}))
    assert fr["receipt"]["status"] == "partial" and "still.unconfirmed" in fr["receipt"]["final_result"]["explanation"], fr

    # Budget exhausted non-final_result -> budget_exhausted.
    be, _ = payload_of_e2e(e2e.call({"code": "print(1)"}))
    assert be.get("code") == "budget_exhausted" and be.get("status") == "rejected", be

    # repeated_in_closeout: closeout window requests_left == reserved, same code+pixel >=2 prior times.
    f = load_f()
    f["counters"]["batches_used"] = 148
    f["save_requested"] = False
    f["required_cells"] = []
    from tools.browser_use_flow_budget import code_digest
    rc = "print('same-repeat')"
    pix = f["frame"]["pixel_sha256"]
    f["recent_pairs"] = [[code_digest(rc), pix], [code_digest(rc), pix]]
    save_f(f)
    rr, env_rr = payload_of_e2e(e2e.call({"code": rc}))
    assert rr.get("code") == "repeated_in_closeout" and rr.get("status") == "rejected" and rr.get("commands") == 0, rr
    assert env_rr is None and load_f()["counters"]["batches_used"] == 148


def test_e2e_ctx_persistence_across_batches_and_help_receipt_and_readback_suggestion(e2e):
    e2e.configure()
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/c')"}))
    rec1 = p1["receipt"]
    fd = Path(rec1["image"]["path"]).parent.parent
    mx, my = model_xy(rec1, 200, 214)

    code1 = (
        "page.ctx['n'] = page.ctx.get('n', 0) + 1\n"
        "try:\n"
        "    page.ctx['budget'] = 999\n"
        "except PermissionError:\n"
        "    page.log('reserved_readonly_ok')\n"
        f"page.clear_and_type({mx:.2f}, {my:.2f}, 'Bob')\n"
    )
    pa, _ = payload_of_e2e(e2e.call({"code": code1, "goal": "Fill name Bob"}))
    assert pa["receipt"]["status"] == "completed", pa
    assert "reserved_readonly_ok" in pa["receipt"].get("log", []), pa["receipt"]
    assert pa["receipt"].get("readback_suggested") == ["Fill name Bob"], pa["receipt"]
    assert pa["receipt"].get("goal") == "Fill name Bob"

    code2 = "page.ctx['n'] = page.ctx.get('n', 0) + 1\npage.log({'ctx_n': page.ctx['n']})\n"
    pb, _ = payload_of_e2e(e2e.call({"code": code2}))
    assert pb["receipt"]["log"][-1] == {"ctx_n": 2}, pb["receipt"]
    ctx_disk = json.loads((fd / "ctx.json").read_text(encoding="utf-8-sig"))
    assert ctx_disk == {"n": 2}, ctx_disk  # host reserved keys never persisted as model-owned ctx

    # Goal confirmation via Decimal readback ('180' vs '180.00') or label match:
    pc, _ = payload_of_e2e(e2e.call({"code": "", "readback": {"Fill name Bob": "Bob"}}))
    assert "readback_suggested" not in pc["receipt"], pc["receipt"]


def test_e2e_first_batch_of_flow_uses_pre_batch_browser_url_for_handoff(e2e):
    from tools.browser_use_flow_io import flow_dir_for

    e2e.configure()
    p1, _ = payload_of_e2e(e2e.call({"code": f"page.navigate('{e2e.base_url}/edit-form')"}))
    assert p1["receipt"]["status"] == "checkpoint"
    # Browser tab is now on /edit-form. Start a brand-new flow (new task_id) whose flow.last_url is empty;
    # its very first batch clicks Save -> before_url must come from pre-batch live browser URL snapshot.
    # Flow B has no prior frame yet -> its batch-1 coordinate_mode is CSS -> click CSS center of #save-btn.
    code = "page.click(640, 585)\nwait_for_load()\npage.wait(0.3)\n"
    ps, _ = payload_of_e2e(e2e.call({"code": code, "save": True}, task_id="fresh-save-task-b"))
    rec_b = ps["receipt"]
    assert rec_b.get("handoff"), f"first batch handoff missed pre-batch browser before_url: {rec_b}"
    assert rec_b["handoff"]["after_url"].endswith("/saved") and "/edit-form" in rec_b["handoff"]["before_url"], rec_b

    fd_b = flow_dir_for(session_id="e2e-sess", task_id="fresh-save-task-b", session=e2e.session_name,
                        home=get_hermes_home())
    assert (fd_b / "handoff.json").is_file() and (fd_b / "verification.json").is_file()


def test_edge_browser_visual_workflow_e2e_smoke(monkeypatch):
    import os
    edge = None
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    roots = [os.environ.get("ProgramFiles(x86)", ""), str(Path(pf).parent / "Program Files (x86)"), pf]
    for base in roots:
        cand = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if base else None
        if cand and cand.is_file():
            edge = str(cand)
            break
    if edge is None:
        pytest.skip("Microsoft Edge binary not found")

    env = VisualE2EEnv(monkeypatch, edge)
    try:
        env.configure()
        p1, env1 = payload_of_e2e(env.call({"code": f"# Edge open\npage.navigate('{env.base_url}/edge')",
                                             "session": f"edge{env.session_name[3:]}"}))
        assert env1 is not None and p1["receipt"]["image"]["model_size"] == [1024, 576], p1
        mx, my = model_xy(p1["receipt"], 640, 360)
        p2, _ = payload_of_e2e(env.call({"code": f"page.click({mx:.2f}, {my:.2f})",
                                          "session": f"edge{env.session_name[3:]}"}))
        assert p2["receipt"]["status"] == "completed" and p2["receipt"]["commands"] == 1, p2
        found = wait_until(lambda: [r for r in env.state.snapshot() if r.get("kind") == "btn_click"], timeout=10)
        assert found and abs(found[0]["x"] - 640) <= 3 and abs(found[0]["y"] - 360) <= 3, found
    finally:
        env.cleanup()


def test_edge_clear_type_prefilled_guard_and_handoff_e2e(monkeypatch):
    """Run non-trivial visual contract actions on Microsoft Edge (second installed Chromium browser)."""
    import os
    edge = None
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    for base in (os.environ.get("ProgramFiles(x86)", ""), str(Path(pf).parent / "Program Files (x86)"), pf):
        cand = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if base else None
        if cand and cand.is_file():
            edge = str(cand)
            break
    if edge is None:
        pytest.skip("Microsoft Edge binary not found")

    env = VisualE2EEnv(monkeypatch, edge)
    try:
        env.configure({"guard": {"forbidden_labels": [], "preserve_prefilled": True}})
        sess = f"edge2{env.session_name[3:]}"
        p1, _ = payload_of_e2e(env.call({"code": f"page.navigate('{env.base_url}/edge2')", "session": sess}))
        rec1 = p1["receipt"]

        # clear_and_type replace non-empty input on Edge (real rawKeyDown Ctrl+A path).
        bx, by = model_xy(rec1, 200, 214)
        pa, _ = payload_of_e2e(env.call({
            "code": f"page.clear_and_type({bx:.2f}, {by:.2f}, 'EdgeAlice')", "session": sess}))
        assert pa["receipt"]["status"] == "completed", pa
        val_p = payload_of_e2e(env.call({"code": "page.log(js(\"document.getElementById('blankfield').value\"))",
                                         "session": sess}))
        assert val_p[0]["receipt"]["log"][0] == "EdgeAlice", val_p[0]["receipt"]

        # Protected prefilled input stays untouched.
        px, py = model_xy(rec1, 200, 134)
        pb, _ = payload_of_e2e(env.call({
            "code": f"page.clear_and_type({px:.2f}, {py:.2f}, 'SHOULD_NOT_WRITE')", "session": sess}))
        assert pb["receipt"].get("error_code") == "host_policy_refused", pb
        val_p2 = payload_of_e2e(env.call({"code": "page.log(js(\"document.getElementById('prefilled').value\"))",
                                          "session": sess}))
        assert val_p2[0]["receipt"]["log"][0] == "ORIGINAL_VALUE", val_p2[0]["receipt"]

        # Save handoff on Edge (same-origin transition to /saved) freezes and records handoff.
        mx, my = model_xy(rec1, 640, 585)
        ps, _ = payload_of_e2e(env.call({
            "code": f"page.click({mx:.2f}, {my:.2f})\nwait_for_load()\npage.wait(0.3)\n",
            "save": True, "session": sess}))
        assert ps["receipt"]["status"] == "completed" and ps["receipt"].get("handoff"), ps
        assert ps["receipt"]["handoff"]["after_url"].endswith("/saved"), ps
    finally:
        env.cleanup()
