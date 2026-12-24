"""Convergence-gate contract: an edit a passing test run confirms ends the run.

hermes_defection.md H-2: the T30 tail made 28 requests and 39 tool calls after its own suite went
green (18 ``node -e`` probes) because nothing told it the work was verified. The gate watches the
tool stream: an edit, then a verification-shaped terminal command that exits 0 -> ``[converged]``
notice on that result; past ``max_calls`` further tool calls, exploration calls are refused as
guardrail refusals until a new edit. Edits and verification commands are never refused, and a run
that never edited never converges (the control client's zero-edit hard-stop regression).
"""
import json

from agent.convergence_gate import (
    ConvergenceBudget,
    ConvergenceTracker,
    convergence_gate,
    is_verification_command,
)


def _terminal(exit_code=0, output="ok"):
    return json.dumps({"output": output, "exit_code": exit_code, "error": None})


def _agent(tracker):
    return type("A", (), {"_convergence_tracker": tracker})()


def _tracker(**budget):
    base = dict(enabled=True, max_calls=2, hard_gate=True)
    base.update(budget)
    return ConvergenceTracker(ConvergenceBudget(**base))


def test_verification_command_shape():
    for cmd in ("python -m pytest -q testing/python/integration.py",
                "PYTHONPATH=src C:/be/venv_pytest/Scripts/python.exe -m pytest -q",
                "npx jest --ci", "TZ=UTC node node_modules/jest/bin/jest.js --ci",
                "mvn.cmd -o -B test -pl gson -Dtest=GsonBuilderTest",
                "./gradlew test", "go test ./...", "cargo test", "python bin/test -C sympy/sets",
                "python -m unittest discover"):
        assert is_verification_command(cmd), cmd
    for cmd in ("node -e \"console.log(1)\"", "python smoke_check.py", "ls -la", "git status",
                "cat src/index.js", "python -c 'import m'", ""):
        assert not is_verification_command(cmd), cmd


def test_edit_then_passing_verification_marks_the_run_converged():
    tracker = _tracker()
    assert tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True})).notice == ""
    # a failing suite is progress, not convergence
    failing = tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(1, "1 failed"))
    assert failing.notice == "" and tracker.snapshot()["converged"] is False

    passed = tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(0, "15 passed"))
    assert "[converged]" in passed.notice and "pytest" in passed.notice
    assert tracker.snapshot()["converged"] is True and tracker.snapshot()["verifications_passed"] == 1


def test_a_run_that_never_edited_never_converges():
    """The control client's regression: a green suite with no edit is not a reason to stop."""
    tracker = _tracker()
    out = tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(0, "3 passed"))
    assert out.notice == "" and out.blocked is False
    assert tracker.snapshot()["converged"] is False
    # a FAILED patch changes nothing either
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": False, "error": "no match"}))
    assert tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(0)).notice == ""


def test_past_max_calls_exploration_is_refused_but_edits_and_verification_still_run():
    tracker = _tracker(max_calls=2)
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    tracker.observe("terminal", {"command": "mvn -o -B test -pl gson"}, _terminal(0))

    # the two calls the notice allows go through, each carrying the converged reminder
    for _ in range(2):
        out = tracker.observe("read_file", {"path": "src/a.py"}, json.dumps({"content": "x"}))
        assert out.blocked is False and "[converged]" in out.notice
    third = tracker.observe("read_file", {"path": "src/a.py"}, json.dumps({"content": "x"}))
    assert third.blocked is True
    assert tracker.observe("search_files", {"pattern": "x"}, json.dumps({"total_count": 1})).blocked is True

    # verification and edits always keep working, and an edit reopens exploration
    assert tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(0)).blocked is False
    assert tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True})).blocked is False
    reopened = tracker.observe("read_file", {"path": "src/b.py"}, json.dumps({"content": "y"}))
    assert reopened.blocked is False and reopened.notice == ""


def test_gate_seam_appends_notices_and_refusals_are_guardrail_refusals():
    from agent.tool_result_classification import is_guardrail_refusal

    tracker = _tracker(max_calls=1)
    agent = _agent(tracker)
    convergence_gate(agent, "write_file", {"path": "a.py"}, json.dumps({"success": True}))
    result = convergence_gate(agent, "terminal", {"command": "npx jest --ci"}, _terminal(0, "Tests: 398 passed"))
    assert result.startswith("{") and "[converged]" in result and json.loads(
        result.split("\n\n[converged]")[0])["exit_code"] == 0

    convergence_gate(agent, "terminal", {"command": "node -e 1"}, _terminal(0))
    blocked = convergence_gate(agent, "read_file", {"path": "src/a.js"}, json.dumps({"content": "x"}))
    assert is_guardrail_refusal(blocked)
    payload = json.loads(blocked)
    assert payload["success"] is False and "answer now" in payload["error"]

    # non-string results, hand-built agents and an already-refused result pass through untouched
    assert convergence_gate(agent, "read_file", {}, [{"type": "text"}]) == [{"type": "text"}]
    assert convergence_gate(_agent(None), "read_file", {}, "raw") == "raw"
    assert convergence_gate(agent, "read_file", {}, blocked) == blocked


def test_disabled_gate_is_inert_and_config_round_trips():
    tracker = ConvergenceTracker(ConvergenceBudget.from_mapping({"enabled": False}))
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    assert tracker.observe("terminal", {"command": "pytest"}, _terminal(0)).notice == ""

    budget = ConvergenceBudget.from_mapping({"max_calls": 5, "hard_gate": False})
    assert budget.max_calls == 5 and budget.hard_gate is False
    # a typo falls back to the default rather than crashing
    assert ConvergenceBudget.from_mapping({"max_calls": "x"}).max_calls == ConvergenceBudget().max_calls

    from hermes_cli.config_defaults import DEFAULT_CONFIG
    section = DEFAULT_CONFIG["convergence_gate"]
    defaults = ConvergenceBudget()
    assert section["enabled"] is defaults.enabled and section["max_calls"] == defaults.max_calls
    assert section["hard_gate"] is defaults.hard_gate
