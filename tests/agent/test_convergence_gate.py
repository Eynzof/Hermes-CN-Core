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
                "python -m unittest discover", "npm test", "cd app && pnpm run test:unit"):
        assert is_verification_command(cmd), cmd
    for cmd in ("node -e \"console.log(1)\"", "python smoke_check.py", "ls -la", "git status",
                "cat src/index.js", "python -c 'import m'", "",
                # naming a test runner in an argument is a read/probe, not a verification run
                "cat jest.config.js", "grep -rn pytest src", "cat mvn.log", "echo mvn test"):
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


def test_gate_seam_attaches_json_notices_and_refusals_are_guardrail_refusals():
    from agent.tool_result_classification import is_guardrail_refusal

    tracker = _tracker(max_calls=1)
    agent = _agent(tracker)
    convergence_gate(agent, "write_file", {"path": "a.py"}, json.dumps({"success": True}))
    result = convergence_gate(agent, "terminal", {"command": "npx jest --ci"}, _terminal(0, "Tests: 398 passed"))
    payload_result = json.loads(result)
    assert result.startswith("{") and "[converged]" in payload_result["_convergence_notice"]
    assert payload_result["exit_code"] == 0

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
    # the shipped default never refuses a tool call (hard_gate is opt-in; finishing comes first)
    assert ConvergenceBudget().hard_gate is False
    # a typo falls back to the default rather than crashing
    assert ConvergenceBudget.from_mapping({"max_calls": "x"}).max_calls == ConvergenceBudget().max_calls

    from hermes_cli.config_defaults import DEFAULT_CONFIG
    section = DEFAULT_CONFIG["convergence_gate"]
    defaults = ConvergenceBudget()
    assert section["enabled"] is defaults.enabled and section["max_calls"] == defaults.max_calls
    assert section["hard_gate"] is defaults.hard_gate is False


def test_terminal_probes_spend_the_post_convergence_budget_and_never_lose_their_output(monkeypatch):
    """hermes_defection.md 2026-12-24 defect 1: T07/T30/T26 answered the paused read_file with
    ``python -c`` / ``node -e`` probes. A terminal probe now costs a unit and escalates the notice;
    it is never replaced by a refusal because the command has already run (its output must reach the
    model), while a read past the line is still refused under hard_gate. A verification command
    keeps running, and one that FAILS reopens the run."""
    tracker = _tracker(max_calls=1)
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(0, "32 passed"))

    probe = tracker.observe("terminal", {"command": "python -c 'import m; print(m.sq)'"}, _terminal(0))
    assert probe.blocked is False and "[converged]" in probe.notice
    over = tracker.observe("terminal", {"command": "node -e 'console.log(1)'"}, _terminal(0))
    assert over.blocked is False and "over the 1 allowed" in over.notice
    # the read past the line is refused under hard_gate (a pure read changes nothing)
    blocked = tracker.observe("read_file", {"path": "src/a.py"}, json.dumps({"content": "x"}))
    assert blocked.blocked is True
    assert tracker.snapshot()["calls_since_convergence"] == 2

    # verification commands keep working, and a FAILING one reopens the run (the edit is not verified)
    assert tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(0)).blocked is False
    reopened = tracker.observe("terminal", {"command": "python -m pytest -q"}, _terminal(1, "1 failed"))
    assert reopened.blocked is False and tracker.snapshot()["converged"] is False
    assert tracker.observe("read_file", {"path": "src/y.py"}, json.dumps({"content": "y"})).blocked is False


def test_default_gate_is_advisory_off_and_enabled_gate_never_blocks_or_claims_a_pause():
    shipped = ConvergenceTracker()  # shipped defaults: advisory-off
    shipped.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    quiet = shipped.observe("terminal", {"command": "pytest -q"}, _terminal(0, "4 passed"))
    assert quiet.notice == "" and quiet.blocked is False

    tracker = ConvergenceTracker(ConvergenceBudget(enabled=True))
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    conv = tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0, "4 passed"))
    assert "[converged]" in conv.notice and "pause" not in conv.notice
    for _ in range(5):
        out = tracker.observe("read_file", {"path": "src/a.py"}, json.dumps({"content": "x"}))
        assert out.blocked is False and "paused" not in out.notice


def test_a_failed_non_json_edit_result_does_not_count_as_a_landed_edit():
    tracker = _tracker()
    tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0))
    # not JSON: no evidence the patch landed -> the run stays un-converged
    assert tracker.observe("patch", {"path": "a.py"}, "Error executing tool 'patch': no match").notice == ""
    assert tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0)).notice == ""


def test_over_budget_notice_escalates_for_calls_the_gate_never_refuses():
    tracker = _tracker(max_calls=1)
    tracker.observe("write_file", {"path": "a.py"}, json.dumps({"success": True}))
    tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0))
    ok = json.dumps({"success": True})
    first = tracker.observe("todo_list", {}, ok)
    assert "[converged]" in first.notice and "over the 1 allowed" not in first.notice
    second = tracker.observe("todo_list", {}, ok)
    assert "over the 1 allowed" in second.notice and "Answer now" in second.notice
