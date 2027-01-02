"""P3 page guard config/scripts and real-child host_policy_refused receipt mapping."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.browser_flow_testkit import VisualEnv, payload_of, read_fake_state
from tools.browser_use_guard import build_guard_script, guard_config_from_workflow, wrap_guard_bypass_expr


def test_guard_script_builder_defaults_and_safe_encoding():
    assert build_guard_script([], False) is None
    g_off = guard_config_from_workflow({"guard": {"forbidden_labels": [], "preserve_prefilled": False}})
    assert g_off["script"] is None

    s = build_guard_script(["提交", "删除"], True)
    assert s is not None
    assert "__hermesGuardInstalled" in s and "__hermesBlockedAction" in s
    assert "提交" in s and "删除" in s and "type=password" in s and "window.__hermesGuardBypass" in s
    assert s.count("window.__hermesGuardInstalled = true") == 1

    s2 = build_guard_script(['bad"quote'], False)
    assert 'bad\\"quote' in s2

    wrapped = wrap_guard_bypass_expr("(() => 42)()")
    assert "window.__hermesGuardBypass = true" in wrapped and "finally" in wrapped
    assert "delete window.__hermesGuardBypass" in wrapped and "(() => 42)()" in wrapped


def test_real_child_blocked_first_click_maps_to_host_policy_refused(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"guard": {"forbidden_labels": ["提交"], "preserve_prefilled": False}},
                   native=True, real_child=True)
    st = read_fake_state(vf.state_path)
    st["block_label_on_click"] = "提交"
    Path(vf.state_path).write_text(json.dumps(st), encoding="utf-8")

    out = payload_of(vf.dispatch({"code": "page.click(40, 40)"}))
    assert out["receipt"]["status"] == "rejected", out
    assert out["receipt"].get("error_code") == "host_policy_refused"
    assert out["receipt"]["commands"] == 0 and out["receipt"].get("effect") == "none"


def test_real_child_prior_success_then_guard_blocked_preserves_commands(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"guard": {"forbidden_labels": ["提交"]}}, native=True, real_child=True)
    st = read_fake_state(vf.state_path)
    st["block_label_on_click"] = "提交"
    st["block_from_click_index"] = 2  # first mousePressed allowed, second blocked
    Path(vf.state_path).write_text(json.dumps(st), encoding="utf-8")

    out = payload_of(vf.dispatch({"code": "page.click(10, 10)\npage.click(20, 20)\n"}))
    assert out["receipt"]["status"] == "stopped", out
    assert out["receipt"]["commands"] == 1
    assert out["receipt"].get("error_code") == "host_policy_refused"
