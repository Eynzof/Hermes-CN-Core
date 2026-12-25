"""Convergence-gate contract (P-100 / P-104 / P-109 + E5 fixes).

An edit confirmed by a passing verification command marks the run converged;
further exploration/probe calls get a cache-safe reminder (and opt-in refusal
when ``hard_gate=True``). E5 fixes:
1. New user turn resets convergence state so follow-up read-only Q&A is never
   polluted by a prior turn's ``[converged]`` state.
2. Help/version flags (``mvn -v``, ``mvn --version``, ``pytest --version``,
   ``pytest -h``) and exit-code-masking chains (``pytest || true``,
   ``npm test || true``, ``pytest ; true``) are never treated as passing
   verification commands.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.convergence_gate import (
    ConvergenceBudget,
    ConvergenceTracker,
    convergence_gate,
    is_verification_command,
)


def _terminal(exit_code: int = 0, output: str = "ok") -> str:
    return json.dumps({"output": output, "exit_code": exit_code, "error": None})


def _agent(tracker):
    return SimpleNamespace(_convergence_tracker=tracker)


def _tracker(**budget):
    base = dict(enabled=True, max_calls=2, hard_gate=True)
    base.update(budget)
    return ConvergenceTracker(ConvergenceBudget(**base))


def test_verification_command_accepts_real_test_runs_and_rejects_probes():
    for cmd in (
        "python -m pytest -q testing/python/integration.py",
        "pytest -v tests/test_app.py",
        "PYTHONPATH=src /venv/bin/python -m pytest -q",
        "npx jest --ci",
        "TZ=UTC node node_modules/jest/bin/jest.js --ci",
        "mvn -o -B test -pl gson -Dtest=GsonBuilderTest",
        "./gradlew test",
        "go test -v ./...",
        "cargo test",
        "python bin/test -C sympy/sets",
        "python -m unittest -v discover",
        "npm test",
        "cd app && pnpm run test:unit",
        "pytest -q && echo ok",
    ):
        assert is_verification_command(cmd), cmd

    for cmd in (
        'node -e "console.log(1)"',
        "python smoke_check.py",
        "ls -la",
        "git status",
        "cat src/index.js",
        "python -c 'import m'",
        "",
        "cat jest.config.js",
        "grep -rn pytest src",
        "cat mvn.log",
        "echo mvn test",
    ):
        assert not is_verification_command(cmd), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "mvn -v",
        "mvn --version",
        "mvn -version",
        "mvnw -v",
        "./gradlew --version",
        "./gradlew -v",
        "pytest --version",
        "pytest -V",
        "pytest -h",
        "pytest --help",
        "pytest --collect-only",
        "python -m pytest --version",
        "python -m pytest -h",
        "jest --version",
        "jest -v",
        "jest --help",
        "npm test --help",
        "go test -h",
        "cargo test --help",
        "pytest || true",
        "pytest -q || true",
        "npm test || true",
        "npm test || :",
        "pytest || echo failed",
        "pytest ; true",
        "pytest\necho done",
        "cd app && pytest || true",
        "mvn test || true",
    ],
)
def test_e5_version_help_and_exit_masked_commands_are_not_verification(cmd):
    assert not is_verification_command(cmd), f"should not count as verification: {cmd}"


def test_edit_then_passing_verification_marks_converged_and_failing_reopens():
    tracker = _tracker(max_calls=1)
    assert tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True})).notice == ""
    failing = tracker.observe("terminal", {"command": "pytest -q"}, _terminal(1, "1 failed"))
    assert failing.notice == "" and tracker.snapshot()["converged"] is False

    passed = tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0, "5 passed"))
    assert "[converged]" in passed.notice and "pytest" in passed.notice
    assert tracker.snapshot()["converged"] is True and tracker.snapshot()["verifications_passed"] == 1

    # Terminal probes spend the shared budget and never lose output even with hard_gate=True.
    probe = tracker.observe("terminal", {"command": "python -c 'print(1)'"}, _terminal(0))
    assert probe.blocked is False and "[converged]" in probe.notice
    over = tracker.observe("terminal", {"command": "node -e 'console.log(1)'"}, _terminal(0))
    assert over.blocked is False and "over the 1 allowed" in over.notice

    # Pure reads are refused past max_calls when hard_gate=True.
    blocked = tracker.observe("read_file", {"path": "src/a.py"}, json.dumps({"content": "x"}))
    assert blocked.blocked is True

    # A failing verification reopens the run.
    reopened = tracker.observe("terminal", {"command": "pytest -q"}, _terminal(1, "1 failed"))
    assert reopened.blocked is False and tracker.snapshot()["converged"] is False
    assert tracker.observe("read_file", {"path": "src/b.py"}, json.dumps({"content": "y"})).blocked is False


def test_zero_edit_or_failed_patch_never_converges():
    tracker = _tracker()
    assert tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0)).notice == ""
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": False, "error": "no match"}))
    assert tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0)).notice == ""
    tracker.observe("patch", {"path": "a.py"}, "Error executing tool 'patch'")
    assert tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0)).notice == ""


def test_default_gate_hard_gate_off_never_refuses():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    section = DEFAULT_CONFIG["convergence_gate"]
    defaults = ConvergenceBudget()
    assert section["enabled"] is defaults.enabled is True
    assert section["max_calls"] == defaults.max_calls == 2
    assert section["hard_gate"] is defaults.hard_gate is False

    tracker = ConvergenceTracker()
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    conv = tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0))
    assert "[converged]" in conv.notice and "pause" not in conv.notice
    for _ in range(5):
        out = tracker.observe("read_file", {"path": "a.py"}, json.dumps({"content": "x"}))
        assert out.blocked is False and "paused" not in out.notice


def test_e5_new_user_turn_resets_convergence_state():
    """Turn 1 edits and passes pytest (converged); turn 2 starts a fresh user message
    and resets convergence state so read-only follow-up Q&A receives no stale [converged] notice."""
    from agent.turn_context import _reset_per_turn_agent_state

    tracker = ConvergenceTracker()
    tracker.observe("patch", {"path": "src/app.py"}, json.dumps({"success": True}))
    conv = tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0, "3 passed"))
    assert "[converged]" in conv.notice
    assert tracker.snapshot()["converged"] is True

    agent = SimpleNamespace(
        _convergence_tracker=tracker,
        _tool_guardrails=SimpleNamespace(reset_for_turn=lambda: None),
        _memory_store=SimpleNamespace(),
        api_mode="anthropic_messages",
        _compression_warning=None,
        max_iterations=10,
        run_budget_seconds=None,
    )
    _reset_per_turn_agent_state(agent)

    snap = tracker.snapshot()
    assert snap["converged"] is False
    assert snap["edited"] is False
    assert snap["calls_since_convergence"] == 0
    # Follow-up read-only Q&A gets zero convergence notices.
    read_out = tracker.observe("read_file", {"path": "src/app.py"}, json.dumps({"content": "ok"}))
    assert read_out.notice == "" and read_out.blocked is False


def test_gate_seam_passes_through_non_string_and_already_refused():
    tracker = _tracker(max_calls=0)
    agent = _agent(tracker)
    tracker.observe("patch", {"path": "a.py"}, json.dumps({"success": True}))
    tracker.observe("terminal", {"command": "pytest -q"}, _terminal(0))
    blocked = convergence_gate(agent, "read_file", {"path": "a.py"}, json.dumps({"content": "x"}))
    assert json.loads(blocked)["guardrail_refusal"] is True
    assert convergence_gate(agent, "read_file", {}, [{"type": "text"}]) == [{"type": "text"}]
    assert convergence_gate(_agent(None), "read_file", {}, "raw") == "raw"
    assert convergence_gate(agent, "read_file", {}, blocked) == blocked
