"""Advisory notice for editing a test's expectation right after a verification failure.

The self-confirming-test failure class is attacked with prompt discipline plus this
gentle, non-blocking reminder on the tool-result seam. It never refuses a call and never hides
the edit; it fires at most once per failed verification run, only for a successful ``patch`` or
``write_file`` on a test-like path.
"""

from __future__ import annotations

import json

from agent.convergence_gate import ConvergenceBudget, ConvergenceTracker
from agent.self_confirming_tests import (
    SelfConfirmingTestTracker,
    self_confirming_test_gate,
    test_like_path as looks_like_test,
)


def _terminal(exit_code: int, output: str = "") -> str:
    return json.dumps({"output": output, "exit_code": exit_code, "error": None})


def _patch_ok(path: str) -> str:
    return json.dumps({"success": True, "path": path, "modified_ranges": [[1, 2]]})


def _write_ok(path: str) -> str:
    return json.dumps({"bytes_written": 42, "resolved_path": path, "files_modified": [path]})


def _agent() -> object:
    return type(
        "A",
        (),
        {
            "_self_confirming_test_tracker": SelfConfirmingTestTracker(),
            "_convergence_tracker": ConvergenceTracker(ConvergenceBudget(enabled=False)),
        },
    )()


def test_test_like_path_matches_only_test_conventions() -> None:
    for path in (
        "tests/test_x.py", "regression_check.py", "src/test_module.py",
        "pkg/__tests__/a.js", "a.test.ts", "foo_test.go", "FooTest.java",
        "spec/a_spec.rb", "C:\\work\\tests\\a.py",
    ):
        assert looks_like_test(path) is True, path
    for path in ("solution.py", "src/index.js", "contest.py", "latest.py", "", None):
        assert looks_like_test(path) is False, path


def test_failed_verification_then_test_patch_gets_one_gentle_reminder() -> None:
    agent = _agent()
    # a failing pytest run arms the reminder
    out = self_confirming_test_gate(agent, "terminal", {"command": "python -m pytest -q"}, _terminal(1, "1 failed"))
    assert out == _terminal(1, "1 failed")
    patched = self_confirming_test_gate(agent, "patch", {"path": "tests/test_contract.py"}, _patch_ok("tests/test_contract.py"))
    payload = json.loads(patched)
    assert payload["success"] is True  # JSON stays machine-parseable
    reminder = payload["_verification_reminder"]
    assert "test file" in reminder and "pytest" in reminder
    assert "re-read the requirement first" in reminder
    assert "Never drop or weaken an assertion" in reminder
    # only once per failed run
    again = self_confirming_test_gate(agent, "patch", {"path": "tests/test_contract.py"}, _patch_ok("tests/test_contract.py"))
    assert "_verification_reminder" not in json.loads(again)


def test_passing_verification_or_non_test_edit_gets_no_reminder() -> None:
    agent = _agent()
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(1))
    # non-test path: no reminder
    ok = self_confirming_test_gate(agent, "patch", {"path": "src/app.py"}, _patch_ok("src/app.py"))
    assert "_verification_reminder" not in json.loads(ok)
    # a subsequent passing run clears the failure
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(0, "3 passed"))
    ok = self_confirming_test_gate(agent, "patch", {"path": "tests/test_app.py"}, _patch_ok("tests/test_app.py"))
    assert "_verification_reminder" not in json.loads(ok)


def test_failed_patch_result_and_non_verification_commands_do_not_arm_or_warn() -> None:
    agent = _agent()
    # `python script.py` is not a verification command
    self_confirming_test_gate(agent, "terminal", {"command": "python smoke_check.py"}, _terminal(1))
    ok = self_confirming_test_gate(agent, "patch", {"path": "tests/test_app.py"}, _patch_ok("tests/test_app.py"))
    assert "_verification_reminder" not in json.loads(ok)
    # a failing verification arms, but a failed patch (error result) does not warn or consume the chance
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(1))
    failed = json.dumps({"success": False, "error": "old_string not found"})
    out = self_confirming_test_gate(agent, "patch", {"path": "tests/test_app.py"}, failed)
    assert out == failed
    ok = self_confirming_test_gate(agent, "patch", {"path": "tests/test_app.py"}, _patch_ok("tests/test_app.py"))
    assert "_verification_reminder" in json.loads(ok)


def test_appended_text_after_the_json_object_does_not_hide_the_outcome() -> None:
    """Other executor seams append notices after the JSON; the fields must still parse."""
    agent = _agent()
    appended = _terminal(1, "1 failed") + "\n\n[dedup notice] same result as before"
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, appended)
    patched = self_confirming_test_gate(agent, "patch", {"path": "tests/test_a.py"}, _patch_ok("tests/test_a.py"))
    payload = json.loads(patched)
    assert "_verification_reminder" in payload
    # A passing verification with appended text still clears the failure.
    passed = _terminal(0, "3 passed") + "\n\n[exploration notice]"
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, passed)
    ok = self_confirming_test_gate(agent, "patch", {"path": "tests/test_b.py"}, _patch_ok("tests/test_b.py"))
    assert "_verification_reminder" not in json.loads(ok)


def test_reminder_attachment_preserves_text_appended_after_the_json() -> None:
    agent = _agent()
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(1))
    patched = self_confirming_test_gate(
        agent, "patch", {"path": "tests/test_a.py"},
        _patch_ok("tests/test_a.py") + "\n\n[dedup notice]",
    )
    payload, end = json.JSONDecoder().raw_decode(patched)
    assert payload["success"] is True
    assert "_verification_reminder" in payload
    assert patched[end:].strip() == "[dedup notice]"


def test_results_without_an_outcome_do_not_arm_or_fail_the_reminder() -> None:
    agent = _agent()
    # A refused verification call (no exit_code) must not count as a failed run.
    refused = json.dumps({"error": "command refused: dangerous pattern"})
    assert self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, refused) == refused
    ok = self_confirming_test_gate(agent, "patch", {"path": "tests/test_a.py"}, _patch_ok("tests/test_a.py"))
    assert "_verification_reminder" not in json.loads(ok)
    # A refused call also never clears an armed failure.
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(1))
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, "plain text, no payload")
    warned = self_confirming_test_gate(agent, "patch", {"path": "tests/test_a.py"}, _patch_ok("tests/test_a.py"))
    assert "_verification_reminder" in json.loads(warned)


def test_write_file_on_a_test_path_gets_the_same_gentle_reminder() -> None:
    agent = _agent()
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(1, "1 failed"))
    # non-test write: nothing
    src = self_confirming_test_gate(agent, "write_file", {"path": "src/app.py"}, _write_ok("src/app.py"))
    assert "_verification_reminder" not in json.loads(src)
    # a refused/failed write changes nothing and does not consume the notice
    failed = json.dumps({"error": "stale write refused"})
    out = self_confirming_test_gate(agent, "write_file", {"path": "tests/test_a.py"}, failed)
    assert out == failed
    written = self_confirming_test_gate(agent, "write_file", {"path": "tests/test_a.py"}, _write_ok("tests/test_a.py"))
    payload = json.loads(written)
    assert payload["bytes_written"] == 42
    assert "test file" in payload["_verification_reminder"]
    # once per failed verification run
    again = self_confirming_test_gate(agent, "write_file", {"path": "tests/test_a.py"}, _write_ok("tests/test_a.py"))
    assert "_verification_reminder" not in json.loads(again)


def test_edit_results_with_no_positive_success_field_are_ignored() -> None:
    agent = _agent()
    self_confirming_test_gate(agent, "terminal", {"command": "pytest -q"}, _terminal(1))
    for tool, result in (("patch", "{}"),
                         ("patch", json.dumps({"modified_ranges": [[1, 2]]})),
                         ("write_file", json.dumps({"success": True})),
                         ("write_file", "not json at all")):
        out = self_confirming_test_gate(agent, tool, {"path": "tests/test_a.py"}, result)
        assert out == result, (tool, result)
    ok = self_confirming_test_gate(agent, "patch", {"path": "tests/test_a.py"}, _patch_ok("tests/test_a.py"))
    assert "_verification_reminder" in json.loads(ok)


def test_tracker_observed_through_the_executor_seam_shape_and_stub_agents_pass_through() -> None:
    agent = _agent()
    tracker = agent._self_confirming_test_tracker
    assert tracker.observe("terminal", {"command": "pytest -q"}, _terminal(1)) == ""
    notice = tracker.observe("patch", {"path": "tests/test_a.py"}, _patch_ok("tests/test_a.py"))
    assert notice.startswith("Verification reminder:")
    # an agent without the tracker (hand-built stubs) is untouched
    stub = object()
    raw = _patch_ok("tests/test_a.py")
    assert self_confirming_test_gate(stub, "patch", {"path": "tests/test_a.py"}, raw) == raw
    # non-string results pass through untouched
    assert self_confirming_test_gate(agent, "read_file", {}, [{"type": "text"}]) == [{"type": "text"}]
