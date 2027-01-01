"""Runtime notices attach inside JSON tool results and default to non-coercive."""

import json
from types import SimpleNamespace

from agent.convergence_gate import ConvergenceBudget, ConvergenceTracker, convergence_gate
from agent.exploration_budget import ExplorationBudget, ExplorationTracker, exploration_gate
from agent.tool_result_json import apply_post_tool_gates, attach_json_note


def test_attach_json_note_keeps_json_parseable():
    raw = json.dumps({"exit_code": 1, "error": None, "output": "boom"})
    out = attach_json_note(raw, "_verification_reminder", "check the contract")
    payload = json.loads(out)
    assert payload["exit_code"] == 1
    assert payload["_verification_reminder"] == "check the contract"


def test_coercive_gates_default_off_and_attach_inside_json_when_enabled():
    assert ConvergenceBudget().enabled is False
    assert ExplorationBudget().enabled is False
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["convergence_gate"]["enabled"] is False
    assert DEFAULT_CONFIG["exploration_budget"]["enabled"] is False

    conv = ConvergenceTracker(ConvergenceBudget(enabled=True, max_calls=2, hard_gate=False))
    agent_conv = SimpleNamespace(_convergence_tracker=conv)
    conv.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    passed = json.dumps({"output": "ok", "exit_code": 0, "error": None})
    out = convergence_gate(agent_conv, "terminal", {"command": "pytest -q"}, passed)
    payload = json.loads(out)
    assert payload["exit_code"] == 0
    assert "[converged]" in payload["_convergence_notice"]

    exp = ExplorationTracker(ExplorationBudget(enabled=True, soft_calls=1, hard_gate=False))
    agent_exp = SimpleNamespace(_exploration_tracker=exp)
    raw = json.dumps({"content": "x = 1"})
    out_exp = exploration_gate(agent_exp, "read_file", {"path": "b.py"}, raw)
    payload_exp = json.loads(out_exp)
    assert payload_exp["content"] == "x = 1"
    assert "[exploration budget]" in payload_exp["_exploration_notice"]


def test_default_trackers_emit_no_nudges():
    exp = ExplorationTracker(ExplorationBudget.from_config({}))
    agent = SimpleNamespace(_exploration_tracker=exp, _convergence_tracker=ConvergenceTracker(ConvergenceBudget.from_config({})))
    raw = json.dumps({"output": "ok", "exit_code": 0})
    for i in range(20):
        out = apply_post_tool_gates(agent, "read_file", {"path": f"f{i}.py"}, raw, "")
        assert json.loads(out).get("_exploration_notice") is None
        assert json.loads(out).get("_convergence_notice") is None
        assert out == raw


def test_combined_executor_gates_leave_no_trailing_text_after_json():
    import agent.tool_result_json as trj

    conv = ConvergenceTracker(ConvergenceBudget(enabled=True, max_calls=5, hard_gate=False))
    conv.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    agent = SimpleNamespace(_convergence_tracker=conv, _exploration_tracker=None, _self_confirming_test_tracker=None)
    raw = json.dumps({"exit_code": 0, "error": None, "output": "2 passed"})
    out = trj.apply_post_tool_gates(agent, "terminal", {"command": "pytest -q"}, raw, "\n\n<system-reminder>repeat</system-reminder>")
    _payload, end = json.JSONDecoder().raw_decode(out)
    assert out[end:] == ""  # nothing appended after '}'
    assert json.loads(out)["exit_code"] == 0


def test_apply_post_tool_gates_dedup_attaches_inside_json():
    agent = SimpleNamespace()
    raw = json.dumps({"exit_code": 0, "error": None, "output": "ok"})
    out = apply_post_tool_gates(agent, "terminal", {"command": "pwd"}, raw, "\n\n<system-reminder>repeated</system-reminder>")
    payload = json.loads(out)
    assert payload["exit_code"] == 0
    assert "system-reminder" in payload["_dedup_reminder"]
