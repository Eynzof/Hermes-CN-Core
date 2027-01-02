"""P3 upload allowlist, host work_id ledger, single-file-input memory and gate wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_constants import get_hermes_home
from tests.browser_flow_testkit import VisualEnv, payload_of
from tools.browser_use_flow_recovery import reconcile_recovery
from tools.browser_use_uploads import UploadLedgerManager


@pytest.fixture
def roots_home(tmp_path, monkeypatch):
    home = tmp_path / "uh_home"
    (home / "attachments").mkdir(parents=True)
    (home / "cache" / "documents").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _make_mgr(roots_home: Path, tmp_path: Path, *, fs_mode="host_local", extra_roots=None, max_bytes=10_000_000):
    ws = tmp_path / "ws_scratch"
    ws.mkdir(parents=True, exist_ok=True)
    fd = tmp_path / "flow_dir"
    fd.mkdir(parents=True, exist_ok=True)
    mgr = UploadLedgerManager(flow_dir=fd, task_id="t1", workspace=str(ws),
                              extra_roots=list(extra_roots or []), max_bytes=max_bytes, browser_fs_mode=fs_mode)
    return mgr, ws, fd


def test_allowed_roots_dedup_and_single_work_dedup(roots_home, tmp_path):
    mgr, ws, fd = _make_mgr(roots_home, tmp_path)
    f1 = roots_home / "attachments" / "inv1.txt"
    f1.write_text("hello", encoding="utf-8")
    wsf = ws / "local_out.txt"
    wsf.write_text("data", encoding="utf-8")

    v1 = mgr.verdict({"work_id": "w1", "files": [str(f1)], "mode": "input", "x_css": 10, "y_css": 20, "target_id": "t"})
    assert v1["ok"] is True and len(v1["files_to_upload"]) == 1
    ledger = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    states = list(ledger["w1"].values())
    assert states == ["in_flight"]

    d1 = mgr.done({"upload_id": v1["upload_id"], "ok": True, "multiple": False})
    assert d1["ok"] is True
    ledger2 = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    assert list(ledger2["w1"].values()) == ["dispatched"]

    # Same work_id same file skipped; different work_id allowed.
    v_dup = mgr.verdict({"work_id": "w1", "files": [str(f1)], "mode": "input"})
    assert v_dup["ok"] is True and v_dup["already_dispatched"] is True and v_dup["files_to_upload"] == []
    v_other = mgr.verdict({"work_id": "w2", "files": [str(f1)], "mode": "input"})
    assert v_other["ok"] is True and not v_other.get("already_dispatched")

    # Partial dedup: w2 gets f1 already dispatched -> passing [f1, wsf] uploads only wsf.
    mgr.done({"upload_id": v_other["upload_id"], "ok": True, "multiple": True})
    v_part = mgr.verdict({"work_id": "w2", "files": [str(f1), str(wsf)], "mode": "input"})
    assert v_part["files_to_upload"] == [str(wsf.resolve())]


def test_outside_paths_traversal_dirs_and_symlink_rejected(roots_home, tmp_path):
    extra = tmp_path / "explicit_extra"
    extra.mkdir()
    mgr, ws, _fd = _make_mgr(roots_home, tmp_path, extra_roots=[str(extra)])
    outside_dir = tmp_path / "outside_zone"
    outside_dir.mkdir()
    outside = outside_dir / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    inside_extra = extra / "allowed_extra.txt"
    inside_extra.write_text("ok", encoding="utf-8")

    ok_extra = mgr.verdict({"work_id": "w", "files": [str(inside_extra)], "mode": "input"})
    assert ok_extra["ok"] is True

    bad_paths = [str(outside), str(ws / ".." / "outside_zone" / "secret.txt"), str(outside_dir)]
    for bp in bad_paths:
        out = mgr.verdict({"work_id": "w_bad", "files": [bp], "mode": "input"})
        assert out["ok"] is False and out["code"] == "unapproved_file", out


@pytest.mark.platforms("posix")
def test_symlink_escape_outside_root_rejected_posix(roots_home, tmp_path):
    mgr, _ws, _fd = _make_mgr(roots_home, tmp_path)
    outside = tmp_path / "outside_target.txt"
    outside.write_text("outside", encoding="utf-8")
    link = roots_home / "attachments" / "link.txt"
    link.symlink_to(outside)
    out = mgr.verdict({"work_id": "ws", "files": [str(link)], "mode": "input"})
    assert out["ok"] is False and out["code"] == "unapproved_file"


def test_work_id_mode_fs_mode_and_size_validation(roots_home, tmp_path):
    mgr, ws, fd = _make_mgr(roots_home, tmp_path, max_bytes=10)
    f = roots_home / "attachments" / "big.bin"
    f.write_bytes(b"x" * 50)
    for wid in ("", "   ", "x" * 161, 123):
        assert mgr.verdict({"work_id": wid, "files": [str(f)], "mode": "input"})["ok"] is False
    assert mgr.verdict({"work_id": "ok", "files": [], "mode": "input"})["ok"] is False
    assert mgr.verdict({"work_id": "ok", "files": ["a"] * 21, "mode": "input"})["ok"] is False
    assert mgr.verdict({"work_id": "ok", "files": [str(f)], "mode": "drop"})["code"] == "unsupported_upload_mode"
    assert mgr.verdict({"work_id": "ok", "files": [str(f)], "mode": "input"})["code"] == "upload_too_large"

    small = roots_home / "attachments" / "s.bin"
    small.write_bytes(b"abc")
    remote_mgr = UploadLedgerManager(flow_dir=fd, workspace=str(ws), browser_fs_mode="remote_or_unknown")
    out_remote = remote_mgr.verdict({"work_id": "r", "files": [str(small)], "mode": "input"})
    assert out_remote["ok"] is False and out_remote["code"] == "upload_filesystem_unreachable"


def test_restart_manager_settles_leftover_in_flight_to_unknown(roots_home, tmp_path):
    mgr, ws, fd = _make_mgr(roots_home, tmp_path)
    f1 = roots_home / "attachments" / "a.txt"
    f1.write_text("a", encoding="utf-8")

    v1 = mgr.verdict({"work_id": "w2", "files": [str(f1)], "mode": "input"})
    assert v1["ok"] is True  # left in_flight (simulated killed child before upload_done)
    mgr2 = UploadLedgerManager(flow_dir=fd, workspace=str(ws), browser_fs_mode="host_local")
    v_retry = mgr2.verdict({"work_id": "w2", "files": [str(f1)], "mode": "input"})
    assert v_retry["ok"] is False and v_retry["code"] == "upload_effect_unknown"
    data = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    assert "unknown" in data["w2"].values()

    other_w = mgr2.verdict({"work_id": "w3", "files": [str(f1)], "mode": "input"})
    assert other_w["ok"] is True, "unknown on w2 must not block an unrelated work_id"


def test_reconcile_clears_unknown_in_real_flow_dir_and_preserves_other_work(roots_home, tmp_path):
    from hermes_constants import get_hermes_home as gh
    from tools.browser_use_flow_io import flow_dir_for, load_flow, save_flow

    home = Path(gh())
    fd = flow_dir_for(session_id="s-up2", task_id="task-up2", session="", home=home)
    ws = tmp_path / "ws2"
    ws.mkdir(exist_ok=True)
    f1 = home / "attachments" / "x.txt"
    f1.write_text("x", encoding="utf-8")

    mgr = UploadLedgerManager(flow_dir=fd, task_id="task-up2", session_id="s-up2",
                              workspace=str(ws), browser_fs_mode="host_local")
    v = mgr.verdict({"work_id": "workA", "files": [str(f1)], "mode": "input"})
    assert v["ok"] is True  # left in_flight intentionally (crash simulation)
    # Add another work's unknown entry directly for precision.
    up = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    up["workB"] = {os.path.normcase(str(f1)): "unknown"}
    (fd / "uploads.json").write_text(json.dumps(up), encoding="utf-8")

    mgr_restart = UploadLedgerManager(flow_dir=fd, workspace=str(ws), browser_fs_mode="host_local")
    r1 = mgr_restart.verdict({"work_id": "workA", "files": [str(f1)], "mode": "input"})
    assert r1["code"] == "upload_effect_unknown"  # settled in_flight -> unknown and blocked

    rec_other = reconcile_recovery(owning_home=str(home), session_id="s-up2", task_id="task-up2", clear_upload_work="workB")
    assert rec_other["ok"] is True, rec_other
    r_still = mgr_restart.verdict({"work_id": "workA", "files": [str(f1)], "mode": "input"})
    assert r_still["code"] == "upload_effect_unknown", "clearing workB must not clear workA unknown"

    rec_a = reconcile_recovery(owning_home=str(home), session_id="s-up2", task_id="task-up2", clear_upload_work="workA")
    assert rec_a["ok"] is True
    after = json.loads((fd / "uploads.json").read_text(encoding="utf-8"))
    assert "unknown" not in (after.get("workA") or {}).values()
    r_ok = mgr_restart.verdict({"work_id": "workA", "files": [str(f1)], "mode": "input"})
    assert r_ok["ok"] is True


def test_corrupt_ledger_fails_closed_and_recovers_via_host_reconcile(roots_home, tmp_path):
    from hermes_constants import get_hermes_home as gh
    from tools.browser_use_flow_io import flow_dir_for

    home = Path(gh())
    fd = flow_dir_for(session_id="s-c", task_id="task-c", session="", home=home)
    ws = tmp_path / "wsc"
    ws.mkdir(exist_ok=True)
    f = home / "attachments" / "c.txt"
    f.write_text("c", encoding="utf-8")
    (fd / "uploads.json").write_text("{not json", encoding="utf-8")

    mgr = UploadLedgerManager(flow_dir=fd, task_id="task-c", session_id="s-c",
                              workspace=str(ws), browser_fs_mode="host_local")
    out = mgr.verdict({"work_id": "w", "files": [str(f)], "mode": "input"})
    assert out["ok"] is False and out["code"] == "upload_ledger_attention"
    assert (fd / "uploads_needs_attention.json").exists()

    rec = reconcile_recovery(owning_home=str(home), session_id="s-c", task_id="task-c", clear_upload_work="w")
    assert rec["ok"] is True and not (fd / "uploads_needs_attention.json").exists()
    assert mgr.verdict({"work_id": "w", "files": [str(f)], "mode": "input"})["ok"] is True


def test_single_file_input_memory_and_pixel_invalidation(roots_home, tmp_path):
    mgr, _ws, fd = _make_mgr(roots_home, tmp_path)
    f1 = roots_home / "attachments" / "1.txt"
    f2 = roots_home / "attachments" / "2.txt"
    f1.write_text("1", encoding="utf-8")
    f2.write_text("2", encoding="utf-8")

    from tools.browser_use_flow_io import load_flow, save_flow
    flow = load_flow(fd)
    flow["frame"] = {"pixel_sha256": "p1", "url": "http://127.0.0.1/a"}
    flow["last_url"] = "http://127.0.0.1/a"
    save_flow(fd, flow)

    v1 = mgr.verdict({"work_id": "w1", "files": [str(f1), str(f2)], "mode": "input", "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v1["ok"] is True
    d1 = mgr.done({"upload_id": v1["upload_id"], "ok": True, "multiple": False})
    assert d1["ok"] is True

    # Same control under a NEW work_id with >1 remaining files refused before dispatch by single_input.
    v2 = mgr.verdict({"work_id": "w1-retry", "files": [str(f1), str(f2)], "mode": "input", "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v2["ok"] is False and v2["code"] == "single_file_input"

    # Same already-dispatched work_id is skipped as already_dispatched before single_file_input (§4.9(c) order).
    v_dup = mgr.verdict({"work_id": "w1", "files": [str(f1), str(f2)], "mode": "input", "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v_dup.get("ok") is True and v_dup.get("already_dispatched") is True

    # Pixel change invalidates single_input memory.
    flow2 = load_flow(fd)
    flow2["frame"]["pixel_sha256"] = "p2-changed"
    save_flow(fd, flow2)
    v3 = mgr.verdict({"work_id": "w3-new", "files": [str(f1), str(f2)], "mode": "input", "x_css": 50, "y_css": 60, "target_id": "t"})
    assert v3["ok"] is True


def test_upload_file_helper_wrapper_default_unchanged_and_guarded(roots_home, tmp_path, monkeypatch):
    from tools import browser_use_shot as shot
    from tools.browser_use_gate import PolicyGate

    calls = []

    def orig_upload(selector, path):
        calls.append((selector, path))
        return path

    orig_upload.__module__ = "browser_harness.helpers"
    fake_cap = lambda *a, **k: "/tmp/s.png"
    fake_cap.__module__ = "browser_harness.helpers"
    helpers = SimpleNamespace(
        capture_screenshot=fake_cap, current_tab=lambda: {"targetId": "1"},
        upload_file=orig_upload, new_tab=lambda u: "1", cdp=lambda *a, **k: {},
    )
    # Default upload_guard=None -> untouched.
    shot.install(helpers, activate="never", upload_guard=None)
    assert helpers.upload_file is orig_upload

    home = Path(get_hermes_home())
    allowed = home / "attachments" / "wrap_ok.txt"
    allowed.parent.mkdir(parents=True, exist_ok=True)
    allowed.write_text("data", encoding="utf-8")
    fd = tmp_path / "flow_wrap"
    fd.mkdir(exist_ok=True)
    mgr = UploadLedgerManager(flow_dir=fd, workspace=str(tmp_path), browser_fs_mode="host_local")

    gate = PolicyGate(task_id="t", flow_dir=fd, upload_manager=mgr)
    spec = gate.start()
    monkeypatch.setenv("BU_POLICY_GATE", spec)
    try:
        shot.install(helpers, activate="never", upload_guard=True)
        assert helpers.upload_file is not orig_upload
        helpers.upload_file("input[type=file]", str(allowed))
        assert len(calls) == 1
        # Second identical selector+file already dispatched -> skipped without calling orig again.
        helpers.upload_file("input[type=file]", str(allowed))
        assert len(calls) == 1

        # User agent_helpers override not wrapped.
        user_calls = []

        def user_upload(selector, path):
            user_calls.append((selector, path))
            return "custom"

        user_upload.__module__ = "agent_helpers"
        h2 = SimpleNamespace(capture_screenshot=fake_cap, current_tab=lambda: {"targetId": "1"},
                             upload_file=user_upload, new_tab=lambda u: "1", cdp=lambda *a, **k: {})
        shot.install(h2, activate="never", upload_guard=True)
        assert h2.upload_file is user_upload
    finally:
        gate.close()


def test_page_upload_through_real_child_and_gate_ledger(monkeypatch, tmp_path):
    from hermes_constants import get_hermes_home as gh
    home = Path(gh())
    (home / "attachments").mkdir(parents=True, exist_ok=True)
    good = home / "attachments" / "child_up.txt"
    good.write_text("child", encoding="utf-8")
    outside = tmp_path / "outside_child.txt"
    outside.write_text("no", encoding="utf-8")

    vf = VisualEnv(monkeypatch, tmp_path, {"upload_ledger": True}, native=True, real_child=True)
    out1 = payload_of(vf.dispatch({"code": f"page.upload(100, 480, {[str(good)]!r}, 'cw1')"}))
    assert out1["receipt"]["status"] == "completed", out1
    from tests.browser_flow_testkit import read_fake_state
    st = read_fake_state(vf.state_path)
    assert st.get("uploads_set") and st["uploads_set"][0] == [str(good.resolve())]
    ledger = json.loads((vf.flow_dir() / "uploads.json").read_text(encoding="utf-8"))
    assert "dispatched" in (ledger.get("cw1") or {}).values()

    n_set_before = len(st.get("uploads_set") or [])
    out2 = payload_of(vf.dispatch({"code": f"page.upload(100, 480, {[str(outside)]!r}, 'cw2')"}))
    assert out2["receipt"]["status"] == "rejected" and out2["receipt"].get("error_code") == "unapproved_file"
    st2 = read_fake_state(vf.state_path)
    assert len(st2.get("uploads_set") or []) == n_set_before, "refused upload must never call DOM.setFileInputFiles"
