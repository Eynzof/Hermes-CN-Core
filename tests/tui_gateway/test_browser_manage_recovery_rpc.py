"""browser.manage resume/reconcile/rearm RPC contract and profile-scoped flow lookup."""

from __future__ import annotations

import pytest

from tui_gateway import server
from tools.browser_use_flow import flow_dir_for, load_flow, save_flow
from tools.browser_use_flow_io import atomic_write_json


def _seed_flow(task_id="rpc-task", session_id=None, reason="handoff", home=None) -> object:
    fd = flow_dir_for(session_id=session_id, task_id=task_id, session="", home=home)
    flow = load_flow(fd)
    flow["key"] = {"session_id": session_id or "", "task_id": task_id, "session": ""}
    flow["frozen"] = True
    flow["freeze_reason"] = reason
    if reason == "recovery":
        flow["recovery"] = {"state": "read_only", "reason": "timeout"}
        atomic_write_json(fd / "recovery.json", flow["recovery"])
    save_flow(fd, flow)
    return fd


def test_browser_manage_resume_unfreezes_handoff_and_returns_connected(monkeypatch, tmp_path):
    monkeypatch.setattr("hermes_cli.config_effective.load_user_config_effective", lambda: {"browser": {}})
    sid = "rpc-sess-1"
    fd = _seed_flow(task_id="rpc-task-1", session_id=sid, reason="handoff")

    resp = server.handle_request({
        "id": "r1", "method": "browser.manage",
        "params": {"action": "resume", "session_id": sid, "task_id": "rpc-task-1"},
    })
    assert "result" in resp, resp
    result = resp["result"]
    assert isinstance(result["connected"], bool) and result.get("messages")
    flow = load_flow(fd)
    assert flow["frozen"] is False


def test_browser_manage_reconcile_clears_recovery_and_unknown_action_4015(monkeypatch):
    sid = "rpc-sess-2"
    fd = _seed_flow(task_id="rpc-task-2", session_id=sid, reason="recovery")
    resp = server.handle_request({
        "id": "r2", "method": "browser.manage",
        "params": {"action": "reconcile", "session_id": sid, "task_id": "rpc-task-2"},
    })
    assert "result" in resp, resp
    assert isinstance(resp["result"]["connected"], bool)
    assert load_flow(fd)["frozen"] is False

    bad = server.handle_request({"id": "r3", "method": "browser.manage", "params": {"action": "use"}})
    assert "error" in bad and bad["error"].get("code") == 4015


def test_browser_manage_unknown_param_key_rejected_by_contract():
    resp = server.handle_request({
        "id": "r4", "method": "browser.manage",
        "params": {"action": "resume", "bogus_param": 1},
    })
    assert "error" in resp
