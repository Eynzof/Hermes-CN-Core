"""Regression tests pinning D:\\office\\hermes_plan.md requirements found missing in review.

Every test here targets a specific plan clause that the first P-112 commit violated.
No model API is used; child-subprocess cases use real Python subprocesses via VisualEnv.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.browser_flow_testkit import VisualEnv, payload_of, read_fake_state
from tools.browser_use_contract import ContractError, validate_args
from tools.browser_use_pb_util import GEOM_EXPR, PbRefused, PbToolError
from tools.browser_use_preamble import make_page_runtime


def _unit_page(tmp_path, **cfg_overrides):
    backend_calls = []
    keys = []

    def cdp(method, _response_timeout=5.0, **params):
        backend_calls.append((method, params))
        if method == "Runtime.evaluate":
            return {"result": {"type": "object", "subtype": "node", "objectId": "obj-fi"}}
        if method == "Runtime.callFunctionOn":
            return {"result": {"type": "boolean", "value": bool(cfg.get("fake_multiple", False))}}
        return {}

    def js(expr, target_id=None):
        if expr == GEOM_EXPR:
            return {"width": 1280, "height": 720, "dpr": 1, "url": "http://127.0.0.1:8765/page"}
        if "__hermesBlockedAction" in expr:
            return ""
        return "http://127.0.0.1:8765/page"

    def press_key(key, modifiers=0):
        keys.append((key, modifiers))

    cfg = {
        "flow_dir": str(tmp_path),
        "code_path": str(tmp_path / "b.py"),
        "batch_json_path": str(tmp_path / "batch-0001.json"),
        "batch_partial_json_path": str(tmp_path / "batch-0001.partial.json"),
        "ctx_path": str(tmp_path / "ctx.json"),
        "page_state_path": str(tmp_path / "page_state.json"),
        "frame_base": str(tmp_path / "frames" / "f-0001.orig"),
        "frame_meta_path": str(tmp_path / "frames" / "f-0001.json"),
        "prev_frame": {
            "sha256": "a" * 64, "path": str(tmp_path / "prev.png"), "url": "http://127.0.0.1:8765/page",
            "model_size": [1024, 576], "orig_size": [1280, 720], "css_viewport": [1280, 720],
        },
        "coordinate_mode": "model",
        "runtime_visual": True,
        "deadline_s": 30.0,
        "guard": {"script": None},
        "upload_ledger": False,
    }
    cfg.update(cfg_overrides)
    Path(cfg["page_state_path"]).write_text(json.dumps({"readback": {}, "url": cfg["prev_frame"]["url"]}),
                                            encoding="utf-8")
    rt, page = make_page_runtime(cfg, {"cdp": cdp, "js": js, "press_key": press_key})
    return rt, page, backend_calls, keys


def test_pre_dispatch_press_refusal_does_not_freeze_flow(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    p1 = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    assert p1["receipt"]["status"] == "completed", p1

    p2 = payload_of(vf.dispatch({"code": "page.press('BogusMod+Enter')"}))
    rec2 = p2["receipt"]
    assert rec2["status"] == "rejected" and rec2.get("effect") == "none", p2
    assert rec2.get("error_code") == "invalid_args", p2
    fd = vf.flow_dir()
    assert not (fd / "recovery.json").exists(), "pre-dispatch Refused must never write recovery.json"

    p3 = payload_of(vf.dispatch({"code": "page.click(12, 12)"}))
    assert p3["receipt"]["status"] == "completed" and p3["receipt"]["commands"] == 1, p3


def test_unknown_key_name_refused_before_any_dispatch(tmp_path):
    _rt, page, calls, _keys = _unit_page(tmp_path)
    with pytest.raises(PbRefused) as ei:
        page.press("NotARealKey")
    assert ei.value.code == "invalid_args"
    assert not [m for m, _ in calls if m.startswith("Input.")], "invalid key dispatched CDP input events"


def test_clear_empty_string_uses_real_harness_backspace_key(tmp_path):
    from browser_harness.helpers import _KEYS

    _rt, page, _calls, keys = _unit_page(tmp_path)
    page.clear_and_type(100, 100, "")
    named_keys = [k for k, _m in keys if len(k) > 1 and k.lower() not in ("control", "controlormeta")]
    assert "Backspace" in named_keys, f"expected harness 'Backspace' key, got {keys}"
    for k in named_keys:
        assert k in _KEYS, f"{k!r} is not a real browser_harness._KEYS entry (vk would be 0)"


def test_fill_texts_validates_all_coordinates_before_typing_any(tmp_path):
    rt, page, calls, _keys = _unit_page(tmp_path)
    with pytest.raises(page.Refused):
        page.fill_texts([(100, 100, "first_text"), (3000, 100, "second_text")])
    assert rt.commands == 0
    assert not [m for m, _ in calls if m in ("Input.dispatchMouseEvent", "Input.insertText")], (
        "item 1 was typed even though item 2 failed pre-validation")


def test_coordinate_geometry_read_failure_fails_closed(tmp_path):
    def bad_js(expr, target_id=None):
        raise RuntimeError("execution context destroyed")

    rt, page, calls, _keys = _unit_page(tmp_path)
    rt.js = bad_js
    with pytest.raises(PbRefused) as ei:
        page.click(100, 100)
    assert ei.value.code == "viewport_changed"
    assert not [m for m, _ in calls if m == "Input.dispatchMouseEvent"]


def test_drag_stops_when_viewport_changes_mid_drag(tmp_path):
    state = {"reads": 0}

    def js(expr, target_id=None):
        if expr == GEOM_EXPR:
            state["reads"] += 1
            w = 1280 if state["reads"] <= 2 else 1500
            return {"width": w, "height": 720, "dpr": 1, "url": "http://127.0.0.1:8765/page"}
        return ""

    rt, page, calls, _keys = _unit_page(tmp_path)
    rt.js = js
    with pytest.raises((PbRefused, PbToolError)):
        page.drag(100, 100, 500, 500)
    moves = [p for m, p in calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseMoved"]
    released = [p for m, p in calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseReleased"]
    assert len(moves) < 12, "drag kept moving all 12 steps after viewport changed"
    assert len(released) <= 1, "expected at most cleanup mouseReleased after abort"


def test_dialog_accepts_explicit_boolean_kwarg_with_default_action(tmp_path):
    from tools.browser_use_gate import PolicyGate

    seen = []

    def fake_respond(args, ctx):
        seen.append(args)
        return {"ok": True, "dialog": {"id": "d1"}}

    gate = PolicyGate(task_id="t", handlers={"dialog_respond": fake_respond}, local_sidecar=True)
    spec = gate.start()
    try:
        _rt, page, _c, _k = _unit_page(tmp_path, gate=spec)
        out = page.dialog(accept=True, prompt_text="hi")
        assert out["action"] == "accept"
        assert seen[-1]["accept"] is True and seen[-1]["prompt_text"] == "hi"
    finally:
        gate.close()


def test_upload_drop_mode_refused_in_p3_even_without_ledger(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"upload_ledger": False}, native=True, real_child=True)
    f = tmp_path / "a.txt"
    f.write_text("a", encoding="utf-8")
    out = payload_of(vf.dispatch({"code": f"page.upload(100, 480, {[str(f)]!r}, 'w-drop', mode='drop')"}))
    rec = out["receipt"]
    assert rec["status"] == "rejected" and rec.get("effect") == "none", out
    assert rec.get("error_code") == "unsupported_upload_mode", out
    st = read_fake_state(vf.state_path)
    assert not st.get("uploads_set"), "mode='drop' silently dispatched setFileInputFiles"


def test_receipt_log_redacted_and_log_truncation_present(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    secret = "sk-ant-api03-" + "B" * 40
    code = (
        "page.log({'order': 'A1'})\n"
        f"page.log({secret!r})\n"
        "page.log('x' * 9000)\n"
    )
    p = payload_of(vf.dispatch({"code": code}))
    rec = p["receipt"]
    assert isinstance(rec.get("log"), list) and len(rec["log"]) == 3, rec.get("log")
    assert "A1" in str(rec["log"][0]), rec["log"]
    assert rec.get("log_truncation") is True, rec
    assert secret not in json.dumps(rec, ensure_ascii=False), "receipt.log leaked unredacted secret"


def test_page_ctx_limit_is_16kib_utf8_bytes(tmp_path):
    _rt, page, _c, _k = _unit_page(tmp_path)
    with pytest.raises((ValueError, PermissionError)):
        page.ctx["cn"] = "汉" * 6000  # ~18,000 UTF-8 bytes > 16 KiB
    assert "cn" not in page.ctx.model_items()
    page.ctx["ok_cn"] = "汉" * 5000  # ~15,000 bytes < 16 KiB
    assert page.ctx["ok_cn"] == "汉" * 5000


def test_multiple_page_readbacks_same_batch_second_overflow_not_accepted(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    vf.dispatch({"code": "page.click(10, 10)"})  # establish prior frame
    code = (
        "r1 = page.readback({'k1': 'a' * 9000})\n"
        "r2 = page.readback({'k2': 'b' * 9000})\n"
        "page.log({'r1': r1['accepted'], 'r2': r2['accepted']})\n"
    )
    payload_of(vf.dispatch({"code": code}))
    rep_files = sorted((vf.flow_dir() / "batches").glob("batch-[0-9][0-9][0-9][0-9].json"))
    rep = json.loads(rep_files[-1].read_text(encoding="utf-8-sig"))
    logged = rep["log"][-1]
    assert logged == {"r1": True, "r2": False}, logged
    flow = vf.flow()
    assert "k1" in flow.get("readback", {}) and "k2" not in flow.get("readback", {})


def test_child_readback_mirror_enforces_prior_frame_url_match(tmp_path):
    from tools.browser_use_flow_io import load_flow
    from tools.browser_use_flow_post import _apply_child_readbacks_and_todo

    vf_dir = tmp_path / "flow"
    vf_dir.mkdir(parents=True, exist_ok=True)
    frame_file = tmp_path / "f.png"
    frame_file.write_bytes(b"png")
    pre_frame = {"sha256": "f" * 64, "path": str(frame_file), "url": "http://x/old"}
    flow = load_flow(vf_dir)
    flow["last_url"] = "http://x/new"
    report = {"readback_accepted": [{"qty": "5"}], "todo_request": None}
    job = {"flow_dir": vf_dir, "readback_changed_pre": False, "pre_last_url": "http://x/new"}
    _ch, rejected = _apply_child_readbacks_and_todo(job, flow, report, pre_frame)
    assert rejected, "page.readback bound to frame whose url != pre-batch last_url must be rejected by host"
    rb_path = vf_dir / "readbacks.json"
    rb_disk = json.loads(rb_path.read_text(encoding="utf-8-sig")) if rb_path.exists() else []
    assert rb_disk == []


def test_progress_unchanged_and_cycle_cover_typing_and_observation_batches():
    from tools.browser_use_flow_budget import PROGRESS_CYCLE_HINT, PROGRESS_SAME_PROGRAM_HINT, record_progress

    flow = {}
    hints = []
    for _ in range(3):
        pr = record_progress(
            flow, code_hash="h1", commands=1, actions={"type_text": 1}, image_changed=False,
            url_changed=False, dialog_changed=False, viewport_changed=False, pixel_sha256="px1",
            non_temp_edit=True, save=False, succeeded=True)
        if pr.get("hint"):
            hints.append(pr["hint"])
    assert PROGRESS_SAME_PROGRAM_HINT in hints, f"unchanged typing program never hinted: {hints}"

    flow2 = {}
    cyc = []
    for i in range(3):
        pr = record_progress(
            flow2, code_hash=f"obs-{i}", commands=0, actions={}, image_changed=False,
            url_changed=False, dialog_changed=False, viewport_changed=False, pixel_sha256="px9",
            non_temp_edit=False, save=False, succeeded=True)
        if pr.get("cycle"):
            cyc.append(pr.get("hint"))
    assert cyc and cyc[-1] == PROGRESS_CYCLE_HINT, f"observation batches cycle hint wrong: {cyc}"


def test_image_edge_zero_preserves_original_size_in_post_processing(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"image_edge": 0}, native=True, real_child=True)
    p = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    assert p["receipt"]["image"]["model_size"] == [1280, 720], p["receipt"]["image"]


def test_zero_action_escape_hatch_navigation_does_not_reuse_stale_frame(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    p1 = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    url1 = p1["receipt"]["image"]["path"]
    p2 = payload_of(vf.dispatch({"code": "goto_url('http://127.0.0.1:8765/after-goto')"}))
    rec2 = p2["receipt"]
    assert rec2["screenshot_reused"] is False, "stale frame reused after URL changed via goto_url"
    flow = vf.flow()
    assert flow["last_url"] == flow["frame"]["url"], (flow["last_url"], flow["frame"]["url"])
    assert rec2["image"]["path"] != url1


def test_frame_reuse_blocked_by_pending_dialog_or_unknown_upload(monkeypatch, tmp_path):
    import tools.browser_use_exec as ex

    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    vf.dispatch({"code": "page.click(10, 10)"})
    flow = vf.flow()
    cfg = vf.box["wf"]
    assert ex._fresh_prior_frame(flow, cfg) is True

    monkeypatch.setattr(ex, "pending_dialogs_for_task", lambda tid: [{"id": "d1", "type": "alert"}], raising=False)
    assert ex._fresh_prior_frame(flow, cfg, task_id="task-1") is False

    monkeypatch.setattr(ex, "pending_dialogs_for_task", lambda tid: [], raising=False)
    atomic = vf.flow_dir() / "uploads.json"
    atomic.write_text(json.dumps({"w1": {"/x": "unknown"}}), encoding="utf-8")
    assert ex._fresh_prior_frame(flow, cfg, task_id="task-1") is False


def test_help_full_text_recoverable_when_stdout_truncated(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    # Case A: help pushed past first 2KiB head -> receipt.help must carry full index (not 'Unknown help topic index').
    p1 = payload_of(vf.dispatch({"code": "print('a' * 2500); print(page.help()); print('z' * 9000)"}))
    rec1 = p1["receipt"]
    assert "help" in rec1, rec1.keys()
    assert "Unknown help topic 'index'" not in rec1["help"], rec1["help"][:200]
    assert "click(" in rec1["help"] and "fill_texts(" in rec1["help"] and "help(topic='')" in rec1["help"]

    # Case B: help printed at very start is already fully visible in output (no loss) or restored via help.
    pa = payload_of(vf.dispatch({"code": "print(page.help()); print('z' * 9000)"}))
    vis = pa["receipt"].get("help") or pa["output"]
    assert "help(topic='')" in vis and "Unknown help topic 'index'" not in vis, vis[-300:]

    code2 = "print('a' * 3000); print(page.help('click')); print(page.help('fill_texts')); print('c' * 6000)"
    p2 = payload_of(vf.dispatch({"code": code2}))
    h2 = p2["receipt"].get("help", "")
    assert "click(" in h2 and "fill_texts(" in h2, "second help section lost after stdout truncation"


def test_report_complete_false_in_timeout_receipt(tmp_path):
    from PIL import Image
    from tools.browser_use_flow_io import atomic_write_json, load_flow, save_flow
    from tools.browser_use_flow_post import post_process_batch

    fd = tmp_path / "flow"
    (fd / "batches").mkdir(parents=True)
    (fd / "frames").mkdir()
    flow = load_flow(fd)
    save_flow(fd, flow)
    prev = tmp_path / "prev.png"
    Image.new("RGB", (1280, 720), (10, 20, 30)).save(prev)
    report = {
        "commands": 2, "actions": {"click": 2}, "dispatch_records": [{"op": "click", "ok": True}],
        "partial": True,
    }
    atomic_write_json(fd / "batches" / "batch-0001.partial.json", report)
    cfg = {"image_edge": 1024}
    page_cfg = {
        "batch_json_path": str(fd / "batches" / "batch-0001.json"),
        "batch_partial_json_path": str(fd / "batches" / "batch-0001.partial.json"),
        "frame_seq": 1, "outer_remaining_s": 10, "deadline_s": 5,
    }
    job = {
        "flow_dir": fd, "flow": flow, "cfg": cfg, "page_cfg": page_cfg, "model_code": "x",
        "goal": None, "save": False, "task_id": "t", "session_id": "s", "session": "",
        "workspace": None, "pre_frame": None, "pre_url": "", "runtime_visual": False,
        "readback_changed_pre": False, "proc": SimpleNamespace(returncode=1, stdout="", stderr=""),
        "timed_out": True, "extra_fields": {},
    }
    res = json.loads(post_process_batch(job))
    assert res["receipt"]["status"] == "timeout"
    assert res["receipt"].get("report_complete") is False, res["receipt"]


def test_effect_info_contains_url_changed_on_navigation(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    vf.dispatch({"code": "page.click(10, 10)"})
    p = payload_of(vf.dispatch({"code": "page.navigate('http://127.0.0.1:8765/next-page')"}))
    rec = p["receipt"]
    assert rec["status"] == "checkpoint"
    assert rec.get("effect_info", {}).get("url_changed") is True, rec.get("effect_info")


def test_error_trace_present_in_receipt_and_redacted(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    secret = "sk-ant-api03-" + "C" * 40
    p = payload_of(vf.dispatch({"code": f"x = 1\nraise ValueError({secret!r})\n"}))
    rec = p["receipt"]
    assert rec["status"] == "stopped" and rec.get("effect") == "none"
    trace = rec.get("error_trace") or rec.get("traceback") or ""
    assert ".py:" in trace and "2" in trace, f"model received no user line info: {rec}"
    assert secret not in json.dumps(rec, ensure_ascii=False)


def test_residual_guard_block_after_command_not_reported_completed(tmp_path):
    cfg_guard = {"script": "window.__guard=1"}
    rt, page, _calls, _keys = _unit_page(tmp_path, guard=cfg_guard)
    checks = {"n": 0}

    def js_guard(expr, target_id=None):
        if expr == GEOM_EXPR:
            return {"width": 1280, "height": 720, "dpr": 1, "url": "http://127.0.0.1:8765/page"}
        if "__hermesBlockedAction" in expr:
            checks["n"] += 1
            return "blocked-label" if checks["n"] >= 3 else ""
        return "http://127.0.0.1:8765/page"

    rt.js = js_guard
    page.click(100, 100)
    rt.finish_and_flush()
    from tools.browser_use_flow_post import classify_batch
    cls = classify_batch(rt.report, True, rt.exit_code, False)
    assert cls["status"] != "completed", f"residual host_policy_refused reported completed: {cls}"
    assert cls["error_code"] == "host_policy_refused"


def test_clear_and_type_aborts_before_select_all_when_click_guard_blocked(tmp_path):
    cfg_guard = {"script": "window.__guard=1"}
    rt, page, calls, keys = _unit_page(tmp_path, guard=cfg_guard)
    reads = {"n": 0}

    def js_guard(expr, target_id=None):
        if expr == GEOM_EXPR:
            return {"width": 1280, "height": 720, "dpr": 1, "url": "http://127.0.0.1:8765/page"}
        if "__hermesBlockedAction" in expr:
            reads["n"] += 1
            return "" if reads["n"] == 1 else "initial-value control protected"
        return "http://127.0.0.1:8765/page"

    rt.js = js_guard
    with pytest.raises(PbRefused) as ei:
        page.clear_and_type(100, 100, "LEAKED_TEXT")
    assert ei.value.code == "host_policy_refused"
    assert rt.commands == 0
    assert not [m for m, _ in calls if m == "Input.insertText"], "typed text after click was guard-blocked"
    assert not [k for k, m in keys if k.lower() == "a" and m], "Ctrl+A sent after click was guard-blocked"


def test_upload_missing_file_input_refuses_without_unknown_ledger_or_freeze(monkeypatch, tmp_path):
    from hermes_constants import get_hermes_home
    from tools.browser_use_flow_io import read_json

    vf = VisualEnv(monkeypatch, tmp_path, {"upload_ledger": True}, native=True, real_child=True)
    st = read_fake_state(vf.state_path)
    st["no_file_input"] = True
    vf.state_path.write_text(json.dumps(st), encoding="utf-8")

    f = Path(get_hermes_home()) / "attachments" / "ok.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("data", encoding="utf-8")
    out = payload_of(vf.dispatch({"code": f"page.upload(100, 480, {[str(f)]!r}, 'w-noinput')"}))
    rec = out["receipt"]
    assert rec["status"] == "rejected" and rec.get("effect") == "none", out
    assert not (vf.flow_dir() / "recovery.json").exists(), "non-file-input target froze browser flow"
    ledger = read_json(vf.flow_dir() / "uploads.json", {})
    assert "w-noinput" not in ledger, f"non-dispatched upload left ledger state: {ledger}"


def _json_read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def test_single_input_memory_only_multi_upload_and_pixel_invalidation(tmp_path):
    from tools.browser_use_flow_io import load_flow, save_flow
    from tools.browser_use_flow_post import _refresh_upload_guard_pixel
    from tools.browser_use_uploads import UploadLedgerManager

    fd = tmp_path / "flow"
    ws = tmp_path / "ws"
    att = tmp_path / "home" / "attachments"
    for d in (fd, ws, att):
        d.mkdir(parents=True, exist_ok=True)
    f1, f2 = att / "1.txt", att / "2.txt"
    f1.write_text("1", encoding="utf-8")
    f2.write_text("2", encoding="utf-8")

    mgr = UploadLedgerManager(flow_dir=fd, task_id="t", workspace=str(ws), extra_roots=[str(att)],
                              browser_fs_mode="host_local")
    flow = load_flow(fd)
    flow["frame"] = {"pixel_sha256": "pxA", "url": "http://x/a", "model_size": [1024, 576]}
    flow["last_url"] = "http://x/a"
    save_flow(fd, flow)

    # 1-file upload to a non-multiple input must NOT memorize single_input (plan line 800: len > 1).
    v0 = mgr.verdict({"work_id": "w0", "files": [str(f1)], "mode": "input", "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v0["ok"] is True
    mgr.done({"upload_id": v0["upload_id"], "ok": True, "multiple": False})
    v_multi = mgr.verdict({"work_id": "w1", "files": [str(f1), str(f2)], "mode": "input",
                          "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v_multi["ok"] is True, "1-file upload wrongly memorized single_file_input"
    mgr.done({"upload_id": v_multi["upload_id"], "ok": True, "multiple": False})
    # Simulate the upload batch's own post_process frame refresh (consumes one-time baseline update).
    _refresh_upload_guard_pixel(fd, flow)
    assert _json_read(fd / "upload_guard.json")["single_input"]["pixel_sha256"] == "pxA"

    # Unrelated batch pixel change must invalidate memory (baseline not rewritten on unrelated batches).
    flow["frame"]["pixel_sha256"] = "pxNewUnrelated"
    save_flow(fd, flow)
    _refresh_upload_guard_pixel(fd, flow)
    v_after_pix = mgr.verdict({"work_id": "w2", "files": [str(f1), str(f2)], "mode": "input",
                              "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v_after_pix.get("ok") is True, f"pixel change failed to invalidate single_input memory: {v_after_pix}"


def test_single_input_uses_remaining_count_and_dedup_before_single_file_block(tmp_path):
    import os
    from tools.browser_use_flow_io import atomic_write_json, load_flow, save_flow
    from tools.browser_use_uploads import UploadLedgerManager

    fd = tmp_path / "flow"
    ws = tmp_path / "ws"
    att = tmp_path / "home" / "attachments"
    for d in (fd, ws, att):
        d.mkdir(parents=True, exist_ok=True)
    f1, f2 = att / "1.txt", att / "2.txt"
    f1.write_text("1", encoding="utf-8")
    f2.write_text("2", encoding="utf-8")
    mgr = UploadLedgerManager(flow_dir=fd, task_id="t", workspace=str(ws), extra_roots=[str(att)],
                              browser_fs_mode="host_local")
    flow = load_flow(fd)
    flow["frame"] = {"pixel_sha256": "pxA", "url": "http://x/a", "model_size": [1024, 576]}
    flow["last_url"] = "http://x/a"
    save_flow(fd, flow)

    # Establish real single_input memory via a successful 2-file upload at (50, 60).
    vb = mgr.verdict({"work_id": "workB", "files": [str(f1), str(f2)], "mode": "input",
                      "x_css": 50, "y_css": 60, "target_id": "t"})
    mgr.done({"upload_id": vb["upload_id"], "ok": True, "multiple": False})

    # Case 1: workA already has f1 dispatched -> input len(files)=2 but remaining len=1 -> allowed.
    nf1 = os.path.normcase(str(f1.resolve()))
    nf2 = os.path.normcase(str(f2.resolve()))
    atomic_write_json(fd / "uploads.json", {"workA": {nf1: "dispatched"}})
    v_rem1 = mgr.verdict({"work_id": "workA", "files": [str(f1), str(f2)], "mode": "input",
                         "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v_rem1.get("ok") is True and len(v_rem1.get("files_to_upload") or []) == 1, v_rem1
    mgr.done({"upload_id": v_rem1["upload_id"], "ok": True, "multiple": False})

    # Case 2: all paths already dispatched under workA -> already_dispatched skip (step 4 before single_file_input step 5).
    atomic_write_json(fd / "uploads.json", {"workA": {nf1: "dispatched", nf2: "dispatched"}})
    v_skip = mgr.verdict({"work_id": "workA", "files": [str(f1), str(f2)], "mode": "input",
                         "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v_skip.get("ok") is True and v_skip.get("already_dispatched") is True, v_skip


def test_corrupt_upload_ledger_reconcile_by_session_without_task_id(tmp_path):
    from tools.browser_use_flow_recovery import reconcile_recovery
    from tools.browser_use_uploads import UploadLedgerManager

    home = tmp_path / "home"
    fd = home / "cache" / "browser-use" / "flows" / "abc123"
    ws = tmp_path / "ws"
    for d in (fd, ws):
        d.mkdir(parents=True)
    (fd / "uploads.json").write_text("{broken", encoding="utf-8")
    mgr = UploadLedgerManager(flow_dir=fd, task_id="tc", session_id="s-corr", workspace=str(ws),
                              extra_roots=[str(home / "attachments")], browser_fs_mode="host_local")
    (home / "attachments").mkdir(exist_ok=True)
    f = home / "attachments" / "a.txt"
    f.write_text("x", encoding="utf-8")
    assert mgr.verdict({"work_id": "w", "files": [str(f)], "mode": "input"})["code"] == "upload_ledger_attention"
    assert (fd / "uploads_needs_attention.json").exists()

    out = reconcile_recovery(owning_home=str(home), session_id="s-corr")
    assert out["ok"] is True, out
    assert not (fd / "uploads_needs_attention.json").exists()


def test_recovery_scan_sorts_by_mtime_before_applying_500_cap(tmp_path):
    import os
    from tools.browser_use_flow_recovery import resume_handoff

    home = tmp_path / "home"
    root = home / "cache" / "browser-use" / "flows"
    root.mkdir(parents=True)
    base_t = 1_700_000_000
    for i in range(505):
        d = root / f"{i:020x}"
        d.mkdir()
        (d / "flow.json").write_text(json.dumps({"key": {"session_id": "s"}, "frozen": False}), encoding="utf-8")
        os.utime(d / "flow.json", (base_t + i, base_t + i))
    newest = root / "ffffffffffffffffffff"
    newest.mkdir()
    (newest / "flow.json").write_text(json.dumps({
        "key": {"session_id": "s", "task_id": "tn", "session": ""},
        "frozen": True, "freeze_reason": "handoff",
    }), encoding="utf-8")
    os.utime(newest / "flow.json", (base_t + 10000, base_t + 10000))

    out = resume_handoff(owning_home=str(home), session_id="s", all_matching=True)
    assert out["ok"] is True and out["resumed"] == 1, out
    assert json.loads((newest / "flow.json").read_text(encoding="utf-8"))["frozen"] is False


def test_recovery_frozen_final_report_carries_recovery_evidence(monkeypatch, tmp_path):
    from tools.browser_use_flow import mark_recovery
    from tools.browser_use_flow_io import load_flow, save_flow

    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    vf.dispatch({"code": "page.click(10, 10)"})
    fd = vf.flow_dir()
    flow = load_flow(fd)
    mark_recovery(fd, flow, "timeout: test")
    save_flow(fd, flow)

    out = payload_of(vf.dispatch({"code": "", "final_result": {"status": "partial", "explanation": "paused"}}))
    rec = out["receipt"]
    assert rec.get("recovery", {}).get("state") == "read_only", rec


def test_local_connect_failure_latches_needs_attention(tmp_path, monkeypatch):
    from hermes_cli.cli_browser_commands import _local_connect
    from tools.browser_use_connection_guard import _entry_dir

    monkeypatch.setattr("tools.browser_use_connection_guard.connection_guard_enabled", lambda: True)
    from hermes_cli import cli_commands_mixin as m
    from hermes_constants import get_hermes_home

    monkeypatch.setattr(m, "_browser_connect", lambda cli, url: False)
    _local_connect(SimpleNamespace(session_id="s"), "http://127.0.0.1:1")
    real_dir = _entry_dir("http://127.0.0.1:1", Path(get_hermes_home()))
    st = json.loads((real_dir / "state.json").read_text(encoding="utf-8"))
    assert st["state"] == "needs_attention", st


def test_rearm_with_task_id_never_clears_all_unrelated_endpoints(tmp_path):
    from tools.browser_use_connection_guard import ConnectionGuardRefused, connection_attempt, rearm_connection

    home = tmp_path / "h"
    ep1, ep2 = "http://127.0.0.1:19401", "http://127.0.0.1:19402"
    with connection_attempt(ep1, enabled=True, home=home, task_id="tA") as att:
        att.fail("fail A")
    with connection_attempt(ep2, enabled=True, home=home, task_id="tB") as att:
        att.fail("fail B")

    out = rearm_connection(task_id="tA", home=home)
    assert out["rearmed"] == 1, out
    with pytest.raises(ConnectionGuardRefused):
        with connection_attempt(ep2, enabled=True, home=home, task_id="tB"):
            pytest.fail("ep2 must remain latched")
    out_unknown = rearm_connection(task_id="nonexistent-task", home=home)
    assert out_unknown["rearmed"] == 0, out_unknown


def test_import_native_verification_partial_counts_is_failed(tmp_path):
    import importlib.util

    p = Path(__file__).resolve().parents[2] / "evals" / "browser_use" / "report.py"
    spec = importlib.util.spec_from_file_location("bu_report_review", p)
    rep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rep)
    ver = rep.import_native_verification(
        tmp_path, {"checks": [{"passed": True}, {"passed": False}], "passed_checks": 1, "total_checks": 2})
    assert ver["status"] == "failed" and ver["matched"] is False, ver
    ver2 = rep.import_native_verification(tmp_path, {"checks": [{"passed": True}], "passed_checks": 1, "total_checks": 1})
    assert ver2["status"] == "passed" and ver2["matched"] is True, ver2


def test_summarize_arms_includes_token_breakdown_workflow_metrics_and_verification():
    import importlib.util

    p = Path(__file__).resolve().parents[2] / "evals" / "browser_use" / "report.py"
    spec = importlib.util.spec_from_file_location("bu_report_review2", p)
    rep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rep)
    rows = [
        {"model": "m", "arm": "visual", "ok": True, "api_calls": 4, "total_tokens": 100,
         "prompt_tokens": 80, "completion_tokens": 20, "wall_s": 10.0,
         "workflow_metrics": {"totals": {"screenshot_captures": 2, "early_readbacks": 1},
                              "status_counts": {"completed": 2}},
         "verification": {"status": "passed"}},
        {"model": "m", "arm": "visual", "ok": False, "api_calls": 6, "total_tokens": 200,
         "prompt_tokens": 150, "completion_tokens": 50, "wall_s": 20.0,
         "workflow_metrics": {"totals": {"screenshot_captures": 3}, "status_counts": {"timeout": 1}},
         "verification": {"status": "failed"}},
    ]
    s = rep.summarize_arms(rows)[0]
    assert s["prompt_tokens_mean"] == 115.0 and s["completion_tokens_mean"] == 35.0, s
    assert s["workflow_totals"]["screenshot_captures"] == 5 and s["workflow_totals"]["early_readbacks"] == 1, s
    assert s["workflow_status_counts"]["timeout"] == 1 and s["workflow_status_counts"]["completed"] == 2, s
    assert s["verification_status_counts"] == {"passed": 1, "failed": 1}, s


def test_three_arm_descriptions_pinned_and_offline_self_check_runs_without_env(monkeypatch):
    import importlib.util
    import tools.browser_use_cli as bu

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("bu_single_run_review", root / "evals/browser_use/single_run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("BUBENCH_PR_TREE", raising=False)
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)

    with monkeypatch.context() as mp:
        mp.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "classic"}})
        with mod.apply_arm_schema_overrides("pr", bu):
            pr_desc = bu._dynamic_schema_overrides()["description"]
        with mod.apply_arm_schema_overrides("prns", bu):
            prns_desc = bu._dynamic_schema_overrides()["description"]
        mp.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "visual"}})
        vis_desc = bu._dynamic_schema_overrides()["description"]

    assert pr_desc == bu._description_header() + bu._HELPERS_DIGEST
    assert prns_desc == bu._description_header() and bu._HELPERS_DIGEST not in prns_desc
    assert "_WORKFLOW" not in vis_desc and "WORKFLOW" in vis_desc and bu._HELPERS_DIGEST in vis_desc
    assert vis_desc != pr_desc

    summary = mod.offline_self_check({})
    assert summary["ok"] is True and summary.get("schema_verified") is True, summary


def test_browser_history_real_wrapped_tool_message_and_placeholders():
    from agent.browser_history import EARLIER_IMAGE_PLACEHOLDER, browser_main_frame_info, apply_browser_history
    from agent.tool_dispatch_helpers import make_tool_result_message
    from tools.browser_use_flow_receipt import make_multimodal_result

    def real_msg(i):
        sha, psha = f"{i:064x}", f"{i+500:064x}"
        env = make_multimodal_result(
            {"success": True, "receipt": {"status": "completed",
                                         "image": {"model_sha256": sha, "pixel_sha256": psha}}},
            b"PNG" + str(i).encode(), "image/png", model_sha256=sha, pixel_sha256=psha,
            screenshot_path=f"/tmp/f{i}.png")
        return make_tool_result_message("browser_exec", env["content"], f"call_{i}")

    m1 = real_msg(1)
    info = browser_main_frame_info(m1)
    assert info and info.get("model_sha256") == f"{1:064x}" and info.get("pixel_sha256"), info

    # rolling_window must use EARLIER_IMAGE_PLACEHOLDER even when adjacent pixel_sha256 are equal.
    m2 = real_msg(2)
    same = json.dumps({"success": True, "receipt": {"image": {
        "model_sha256": f"{2:064x}", "pixel_sha256": info["pixel_sha256"]}}})
    parts = [dict(p) if isinstance(p, dict) else p for p in m2["content"]]
    for p in parts:
        if isinstance(p, dict) and p.get("type") == "text":
            p["text"] = "<untrusted_tool_result source=\"browser_exec\">\n" + same + "\n</untrusted_tool_result>"
    m2["content"] = parts
    out = [real_msg(0), m2, real_msg(3)]
    wf = {"mode": "visual", "history_window_mode": "rolling_window", "history_images": 1}
    apply_browser_history(out, wf)
    texts = [p.get("text") for p in out[0]["content"] if isinstance(p, dict) and p.get("type") == "text"]
    assert any(t == EARLIER_IMAGE_PLACEHOLDER for t in texts), texts


def test_compaction_state_block_has_plan_keys_and_full_tool_call_ids(monkeypatch):
    from hermes_constants import get_hermes_home
    from tools.browser_use_flow_io import flow_dir_for, load_flow, save_flow
    from agent.browser_history import BROWSER_STATE_MARKER, append_compaction_state

    monkeypatch.setattr("tools.browser_session_cloud.browser_section",
                        lambda: {"workflow": {"mode": "visual", "history_images": 3}})
    home = get_hermes_home()
    fd = flow_dir_for(session_id="s-comp", task_id="t-comp", session="", home=home)
    flow = load_flow(fd)
    flow["key"] = {"session_id": "s-comp", "task_id": "t-comp", "session": ""}
    flow["goal"] = "Goal X"
    flow["required_cells"] = ["r1.qty"]
    save_flow(fd, flow)

    long_id = "call_0123456789abcdefFULLID"
    msgs = [{"role": "assistant", "tool_calls": [{"id": long_id, "function": {"name": "browser_exec"}}]}]
    out = append_compaction_state("Summary", session_id="s-comp", messages=msgs)
    block = json.loads(out.split(BROWSER_STATE_MARKER, 1)[1].strip())
    for k in ("task_goal", "frame", "todo", "readback_required", "readback_suggested",
              "readback_pending_count", "budget", "recent"):
        assert k in block, f"missing compaction key {k}: {block.keys()}"
    assert block["readback_pending_count"] == 1
    assert isinstance(block["readback_required"], list) and block["readback_required"] == ["r1.qty"]
    assert block["recent"] and block["recent"][-1]["tool_call_id"] == long_id


def test_guard_wired_into_supervisor_frame_domains_and_guard_injected_in_receipt(monkeypatch, tmp_path):
    import asyncio
    from tools.browser_supervisor_frames import FrameTrackingMixin

    sent = []

    class DummySup(FrameTrackingMixin):
        async def _cdp(self, method, params=None, session_id=None, timeout=5.0, **kw):
            sent.append((method, params, session_id))
            return {}

    sup = DummySup()
    asyncio.run(sup._enable_page_domains("s1", timeout=2.0))
    assert not [m for m, _p, _s in sent if m == "Page.addScriptToEvaluateOnNewDocument"]

    sent.clear()
    sup._workflow_guard_script = "window.__g=1"
    asyncio.run(sup._enable_page_domains("s1", timeout=2.0))
    assert [m for m, _p, _s in sent if m == "Page.addScriptToEvaluateOnNewDocument"], sent

    vf = VisualEnv(monkeypatch, tmp_path, {"guard": {"forbidden_labels": ["提交"]}}, native=True, real_child=True)
    p = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    rec = p["receipt"]
    assert rec.get("viewport", {}).get("guard_injected") is True or rec.get("guard_coverage", {}).get("injected") is True, rec


def test_guarded_upload_file_accepts_keyword_files(tmp_path, monkeypatch):
    from tools import browser_use_shot as shot
    from tools.browser_use_gate import PolicyGate
    from tools.browser_use_uploads import UploadLedgerManager
    from hermes_constants import get_hermes_home

    f = Path(get_hermes_home()) / "attachments" / "kw_files.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("data", encoding="utf-8")
    calls = []

    def orig(selector, path):
        calls.append((selector, path))

    mgr = UploadLedgerManager(flow_dir=tmp_path / "fd", workspace=str(tmp_path), browser_fs_mode="host_local")
    gate = PolicyGate(task_id="t", upload_manager=mgr)
    spec = gate.start()
    monkeypatch.setenv("BU_POLICY_GATE", spec)
    try:
        wrapped = shot.make_guarded_upload_file(orig)
        wrapped(selector="input[type=file]", files=[str(f)])
        assert len(calls) == 1
    finally:
        gate.close()


def test_build_chromium_argv_only_adds_visual_window_size_on_packaged(monkeypatch, tmp_path):
    import tools.browser_launcher as bl
    import tools.browser_session_cloud as bsc

    def fake_cfg(key, default=None, parse=None):
        if key == "workflow":
            return {"mode": "visual", "viewport": {"width": 1280, "height": 720}}
        return []

    monkeypatch.setattr(bsc, "browser_cfg", fake_cfg)
    udd = str(tmp_path / "udd")
    nonpack = bl.build_chromium_argv("chrome.exe", udd, packaged=False, headed=True,
                                     sandbox_bypass=False, extra_args=())
    pack = bl.build_chromium_argv("chrome.exe", udd, packaged=True, headed=True,
                                  sandbox_bypass=False, extra_args=())
    assert not any(a.startswith("--window-size") for a in nonpack), nonpack
    assert "--window-size=1280,720" in pack


def test_ctrl_shortcut_uses_raw_keydown_without_text_not_literal_char(tmp_path):
    _rt, page, calls, keys = _unit_page(tmp_path)
    page.press("Control+A")
    kd = [p for m, p in calls if m == "Input.dispatchKeyEvent" and p.get("type") == "rawKeyDown"]
    assert kd and kd[0].get("windowsVirtualKeyCode") == 65, kd
    assert all("text" not in p for _m, p in calls if _m == "Input.dispatchKeyEvent"), calls
    assert not [k for k in keys if k[0] == "a"], f"press(Control+A) used text-emitting press_key: {keys}"


def test_batch_report_dispatch_params_records_projected_css_not_in_receipt(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, native=True, real_child=True)
    p1 = payload_of(vf.dispatch({"code": "page.click(10, 10)"}))
    p2 = payload_of(vf.dispatch({"code": "page.click(512, 288)"}))
    bdir = vf.flow_dir() / "batches"
    bfiles = sorted(bdir.glob("batch-[0-9][0-9][0-9][0-9].json"))
    rep2 = json.loads(bfiles[-1].read_text(encoding="utf-8-sig"))
    dp = rep2.get("dispatch_params") or []
    assert dp and round(dp[-1]["x_css"]) == 640 and round(dp[-1]["y_css"]) == 360, dp
    assert "640" not in json.dumps(p2["receipt"]), "projected CSS coords leaked into model receipt"
    assert p1["receipt"]["status"] == "completed"


def test_eviction_aligned_compacts_window_on_compaction_session_rotation(monkeypatch):
    from types import SimpleNamespace
    from agent.browser_history import apply_browser_history_for_agent, browser_main_frame_info
    from tools.browser_use_flow_receipt import make_multimodal_result

    monkeypatch.setattr("tools.browser_session_cloud.browser_section", lambda: {
        "workflow": {"mode": "visual", "history_window_mode": "eviction_aligned", "history_images": 2}})

    def bmsg(i):
        sha, psha = f"{i:064x}", f"{i+100:064x}"
        env = make_multimodal_result(
            {"success": True, "receipt": {"image": {"model_sha256": sha, "pixel_sha256": psha}}},
            b"PNG" + str(i).encode(), "image/png", model_sha256=sha, pixel_sha256=psha, screenshot_path=f"/f/{i}.png")
        return {"role": "tool", "name": "browser_exec", "tool_call_id": f"tc{i}", "content": list(env["content"])}

    canonical = [bmsg(1), bmsg(2), bmsg(3), bmsg(4)]
    agent = SimpleNamespace(session_id="sess-1")
    req1 = list(canonical)
    n1 = apply_browser_history_for_agent(agent, req1, set())
    assert n1 == 0, "first baseline request must not rewrite images"

    # Compaction boundary rotates session_id -> prefix rebuilt -> window trims to history_images=2.
    agent.session_id = "sess-2"
    req2 = list(canonical)
    n2 = apply_browser_history_for_agent(agent, req2, set())
    assert n2 >= 2, f"compaction boundary did not trim window images: {n2}"
    with_img = sum(1 for m in req2 if isinstance(m.get("content"), list) and any(
        isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"]))
    assert with_img == 2, f"expected newest 2 browser images kept after compaction trim, got {with_img}"
    # Original message dicts themselves untouched (only request-copy list slots replaced).
    assert all(browser_main_frame_info(m) for m in canonical)


def test_spec_coordinate_static_ceiling_allows_large_model_frames_but_rejects_huge():
    assert validate_args("click", (9000, 10))["x"] == 9000
    with pytest.raises(ContractError):
        validate_args("click", (99999, 10))


def test_single_input_invalidated_by_click_on_different_control(tmp_path):
    import json as _json
    from tools.browser_use_flow_io import atomic_write_json, load_flow, save_flow
    from tools.browser_use_uploads import UploadLedgerManager, invalidate_single_input_on_clicks

    fd = tmp_path / "flow"
    ws = tmp_path / "ws"
    att = tmp_path / "att"
    for d in (fd, ws, att):
        d.mkdir(parents=True, exist_ok=True)
    f1, f2 = att / "a.txt", att / "b.txt"
    f1.write_text("a", encoding="utf-8")
    f2.write_text("b", encoding="utf-8")
    mgr = UploadLedgerManager(flow_dir=fd, task_id="t", workspace=str(ws), extra_roots=[str(att)],
                              browser_fs_mode="host_local")
    flow = load_flow(fd)
    flow["frame"] = {"pixel_sha256": "pxSame", "url": "http://x/a", "model_size": [1024, 576]}
    flow["last_url"] = "http://x/a"
    save_flow(fd, flow)
    v = mgr.verdict({"work_id": "wA", "files": [str(f1), str(f2)], "mode": "input",
                     "x_css": 50, "y_css": 60, "target_id": "t"})
    mgr.done({"upload_id": v["upload_id"], "ok": True, "multiple": False})
    assert (fd / "upload_guard.json").exists()

    # Click at same control -> memory kept; click at distant control -> memory cleared (plan line 803).
    same_click = {"dispatch_records": [{"op": "click", "ok": True, "params": {"x_css": 51, "y_css": 60}}]}
    invalidate_single_input_on_clicks(fd, same_click)
    ug = _json.loads((fd / "upload_guard.json").read_text(encoding="utf-8-sig"))
    assert isinstance(ug.get("single_input"), dict)

    other_click = {"dispatch_records": [{"op": "click", "ok": True, "params": {"x_css": 600, "y_css": 300}}]}
    invalidate_single_input_on_clicks(fd, other_click)
    ug2 = _json.loads((fd / "upload_guard.json").read_text(encoding="utf-8-sig"))
    assert ug2.get("single_input") is None


def test_orchestrate_default_arms_interleaved_and_help_safe():
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[2] / "evals" / "browser_use" / "orchestrate.py"
    proc = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True,
                          encoding="utf-8", timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    compact_help = " ".join(proc.stdout.split())
    assert "pr,visual" in proc.stdout and "default: pr,visual" in compact_help


def test_compare_visual_gate_reduction_math():
    import importlib.util

    p = Path(__file__).resolve().parents[2] / "evals" / "browser_use" / "report.py"
    spec = importlib.util.spec_from_file_location("bu_report_gate_cmp", p)
    rep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rep)
    summary = [
        {"model": "m", "arm": "pr", "api_calls_median": 100.0, "tokens_median": 10000.0, "wall_s_mean": 100.0,
         "ok_count": 8, "pass_rate": 0.8, "n": 10},
        {"model": "m", "arm": "visual", "api_calls_median": 80.0, "tokens_median": 9000.0, "wall_s_mean": 95.0,
         "ok_count": 9, "pass_rate": 0.9, "n": 10},
    ]
    out = rep.compare_visual_gate(summary, "m")
    assert out["comparable"] and out["meets_reduction_gate"] and out["pass_non_regression"], out
    assert abs(out["request_reduction"] - 0.20) < 1e-9, out


def _fake_frame_rt(tmp_path, cdp_impl):
    import time
    from types import SimpleNamespace

    cfg = {
        "frame_base": str(tmp_path / "frame-0001.orig"),
        "frame_meta_path": str(tmp_path / "frame-0001.json"),
        "viewport": {"width": 1280, "height": 720},
        "activate_for_capture": True,
    }
    return SimpleNamespace(
        cfg=cfg, cdp=cdp_impl, js=lambda expr: {"width": 1280, "height": 720, "dpr": 1, "url": "http://x/"},
        helpers={"current_tab": lambda: {"targetId": "tab-1"}},
        deadline=time.monotonic() + 60, pin_applied=False, measured_geometry={},
        frame_captured=False, frame_meta={}, frame_error=None,
    )


def test_pb_frame_capture_retries_and_activates_owned_tab(tmp_path):
    import base64

    from tools.browser_use_pb_frame import pb_capture_main_frame

    seen = []

    def fake_cdp(method, **kw):
        seen.append((method, kw))
        if method == "Target.activateTarget":
            return {}
        assert method == "Page.captureScreenshot"
        if sum(1 for m, _ in seen if m == "Page.captureScreenshot") < 3:
            raise RuntimeError("{'code': -32000, 'message': 'Not attached to an active page'}")
        return {"data": base64.b64encode(b"fake-png-bytes").decode("ascii")}

    rt = _fake_frame_rt(tmp_path, fake_cdp)
    pb_capture_main_frame(rt)
    assert rt.frame_captured is True and rt.frame_error is None
    assert Path(rt.frame_meta["path"]).read_bytes() == b"fake-png-bytes"
    assert any(m == "Target.activateTarget" and p.get("targetId") == "tab-1" for m, p in seen)


def test_pb_frame_capture_failure_records_error_without_file(tmp_path):
    from tools.browser_use_pb_frame import pb_capture_main_frame

    def fail_cdp(method, **kw):
        if method == "Target.activateTarget":
            return {}
        raise TimeoutError("timed out")

    rt = _fake_frame_rt(tmp_path, fail_cdp)
    pb_capture_main_frame(rt)
    assert rt.frame_captured is False
    assert (rt.frame_error or "").startswith("screenshot capture failed:")
    assert not list(tmp_path.glob("*.orig.*"))
