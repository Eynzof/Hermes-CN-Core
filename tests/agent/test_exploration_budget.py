"""Exploration-budget contract: converge from read/search to edit-and-test.

hermes_defection.md H-1/H-3: 40% of one client's tool calls were read_file/search_files and the
tasks it lost were the ones that spent 15+ exploration calls before the first edit. The tracker
counts exploration calls since the last edit, warns once at the soft line, refuses further
``search_files`` at the hard line, and resets on every patch/write_file.
"""
import json

import pytest

from agent.exploration_budget import (
    ExplorationBudget,
    ExplorationTracker,
    build_tracker,
)


def _tracker(**budget):
    """Tracker with the per-target limits parked out of the way unless the test sets them."""
    base = dict(enabled=True, soft_calls=3, hard_calls=5, search_repeat_limit=99,
                reads_per_dir_limit=99, hard_gate=True)
    base.update(budget)
    return ExplorationTracker(ExplorationBudget(**base))


def test_soft_notice_fires_once_then_an_edit_resets_the_budget():
    tracker = _tracker()
    assert tracker.observe("read_file", {"path": "pkg/a.py"}).notice == ""
    assert tracker.observe("read_file", {"path": "pkg/b.py"}).notice == ""
    notice = tracker.observe("read_file", {"path": "pkg/c.py"}).notice
    assert "[exploration budget]" in notice and "edit" in notice and "3 read/search calls" in notice
    # once per soft line: the next exploration call adds nothing on its own
    assert tracker.observe("read_file", {"path": "pkg/d.py"}).notice == ""
    assert tracker.snapshot()["calls_since_edit"] == 4

    tracker.observe("patch", {"path": "pkg/a.py"})
    snap = tracker.snapshot()
    assert snap["calls_since_edit"] == 0 and snap["edits"] == 1
    # the slate is clean: the soft line fires again only after a fresh 3-call run
    assert tracker.observe("read_file", {"path": "pkg/a.py"}).notice == ""
    assert tracker.observe("read_file", {"path": "pkg/b.py"}).notice == ""
    assert "[exploration budget]" in tracker.observe("read_file", {"path": "pkg/c.py"}).notice


def test_hard_line_refuses_search_files_and_repeat_reads_but_a_fresh_path_stays_readable():
    tracker = _tracker(soft_calls=2, hard_calls=3)
    tracker.observe("read_file", {"path": "pkg/a.py"})
    tracker.observe("read_file", {"path": "pkg/b.py"})
    assert tracker.observe("read_file", {"path": "pkg/c.py"}).blocked is False

    blocked = tracker.observe("search_files", {"pattern": "foo", "path": "pkg"})
    assert blocked.blocked is True and blocked.calls_since_edit == 3
    # a refused search does not spend another unit, so the model cannot walk past the line
    assert tracker.observe("search_files", {"pattern": "bar", "path": "pkg"}).blocked is True
    assert tracker.snapshot()["calls_since_edit"] == 3
    # a re-read of a file already in context is refused past the line, naming the path...
    repeat = tracker.observe("read_file", {"path": "pkg/c.py"})
    assert repeat.blocked is True and repeat.blocked_target == "pkg/c.py"
    assert "pkg/c.py is paused" in json.loads(repeat.blocked_result("read_file", budget=tracker.budget))["error"]
    # ...but patch context stays reachable through a path this session has not read yet
    assert tracker.observe("read_file", {"path": "pkg/d.py"}).blocked is False

    tracker.observe("write_file", {"path": "pkg/new.py"})
    assert tracker.observe("search_files", {"pattern": "foo", "path": "pkg"}).blocked is False
    assert tracker.observe("read_file", {"path": "pkg/c.py"}).blocked is False


def test_hard_gate_off_keeps_searching():
    tracker = _tracker(soft_calls=1, hard_calls=2, hard_gate=False)
    for _ in range(4):
        assert tracker.observe("search_files", {"pattern": "x", "path": "pkg"}).blocked is False
    assert tracker.snapshot()["calls_since_edit"] == 4


def test_repeated_search_target_and_directory_reads_raise_their_own_notice():
    tracker = _tracker(soft_calls=99, hard_calls=100, search_repeat_limit=2, reads_per_dir_limit=2)
    assert tracker.observe("search_files", {"pattern": "a", "path": "pkg/sub"}).notice == ""
    repeat = tracker.observe("search_files", {"pattern": "b", "path": "pkg/sub"}).notice
    assert "search #2" in repeat and "pkg/sub" in repeat

    assert tracker.observe("read_file", {"path": "pkg/sub/x.py"}).notice == ""
    reads = tracker.observe("read_file", {"path": "pkg/sub/y.py"}).notice
    assert "2 read_file calls in pkg/sub" in reads


def test_rereading_the_same_file_notices_and_the_defaults_are_the_tightened_ones():
    """Round 2: reading one file again is its own notice (T30 read the same files repeatedly), and
    the shipped defaults are the tightened 5/10 lines the next benchmark run is measured against."""
    tracker = _tracker(soft_calls=99, hard_calls=100, file_read_repeat_limit=2, reads_per_dir_limit=99)
    assert tracker.observe("read_file", {"path": "src/a.js"}).notice == ""
    again = tracker.observe("read_file", {"path": "src/a.js"}).notice
    assert "src/a.js has been read 2 times" in again and "patch it" in again
    # a different file is not a repeat, and the notice fires once per file per budget period
    assert tracker.observe("read_file", {"path": "src/b.js"}).notice == ""
    assert tracker.observe("read_file", {"path": "src/a.js"}).notice == ""
    assert tracker.snapshot()["reads_by_file"] == {"src/a.js": 3, "src/b.js": 1}

    defaults = ExplorationBudget()
    assert (defaults.soft_calls, defaults.hard_calls) == (5, 10)
    assert defaults.file_read_repeat_limit == 2 and defaults.search_repeat_limit == 2
    assert defaults.reads_per_dir_limit == 6
    # never refuse a read/search mid-task unless the operator opts in
    assert defaults.hard_gate is False
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    section = DEFAULT_CONFIG["exploration_budget"]
    assert section["soft_calls"] == defaults.soft_calls and section["hard_calls"] == defaults.hard_calls
    assert section["file_read_repeat_limit"] == defaults.file_read_repeat_limit
    assert section["search_repeat_limit"] == defaults.search_repeat_limit
    assert section["reads_per_dir_limit"] == defaults.reads_per_dir_limit
    assert section["hard_gate"] is defaults.hard_gate is False


def test_disabled_budget_never_notices_or_blocks():
    tracker = _tracker(enabled=False, soft_calls=1, hard_calls=1)
    for _ in range(3):
        outcome = tracker.observe("search_files", {"pattern": "x", "path": "."})
        assert outcome.notice == "" and outcome.blocked is False
    assert tracker.snapshot()["calls_since_edit"] == 0


def test_hard_calls_cannot_undercut_soft_calls_and_bad_values_fall_back():
    budget = ExplorationBudget.from_mapping(
        {"soft_calls": 6, "hard_calls": 2, "search_repeat_limit": "x", "enabled": "yes"})
    assert budget.soft_calls == 6 and budget.hard_calls == 6
    assert budget.search_repeat_limit == ExplorationBudget().search_repeat_limit
    assert budget.enabled is False  # a non-bool string keeps the (advisory-off) default
    assert ExplorationBudget.from_mapping(None) == ExplorationBudget()


def test_tracker_is_built_from_the_config_section(monkeypatch):
    assert build_tracker({}).budget == ExplorationBudget()
    assert build_tracker({"exploration_budget": {"soft_calls": 4}}).budget.soft_calls == 4
    assert build_tracker({"exploration_budget": {"enabled": False}}).budget.enabled is False
    # an unreadable config keeps the defaults (never raises)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: (_ for _ in ()).throw(OSError("boom")))
    assert build_tracker(None).budget == ExplorationBudget()


# ── executor seam ──────────────────────────────────────────────────────────

def _agent(tracker):
    from types import SimpleNamespace
    return SimpleNamespace(_exploration_tracker=tracker)


def test_executor_gate_attaches_the_notice_inside_json_result():
    import json
    from agent.exploration_budget import exploration_gate as _exploration_gate

    agent = _agent(_tracker(soft_calls=1, hard_calls=3))
    first = _exploration_gate(agent, "read_file", {"path": "pkg/a.py"}, '{"content": "x"}')
    payload = json.loads(first)
    assert payload["content"] == "x"
    assert payload["_exploration_notice"] == (
        "[exploration budget] 1 read/search calls since the last edit. Stop exploring: edit the file "
        "you already found (patch/write_file), then run the narrowest test. The budget resets after an "
        "edit — search_files pauses at 3 calls."
    )


def test_executor_gate_blocks_search_at_the_hard_line_as_a_guardrail_refusal():
    from agent.exploration_budget import exploration_gate as _exploration_gate
    from agent.tool_guardrails import classify_tool_failure
    from agent.tool_result_classification import is_guardrail_refusal

    agent = _agent(_tracker(soft_calls=1, hard_calls=1))
    _exploration_gate(agent, "read_file", {"path": "pkg/a.py"}, '{"content": "x"}')
    blocked = _exploration_gate(agent, "search_files", {"pattern": "x", "path": "."}, '{"matches": []}')
    payload = json.loads(blocked)
    assert payload["success"] is False and payload["guardrail_refusal"] is True
    assert payload["exploration_budget"]["calls_since_edit"] == 1
    assert "patch/write_file" in payload["error"]
    assert is_guardrail_refusal(blocked)
    # a refusal is not a tool failure: it must not feed the repeated-failure streak
    assert classify_tool_failure("search_files", blocked) == (False, "")


def test_executor_gate_passes_through_stub_agents_and_non_strings():
    from types import SimpleNamespace

    from agent.exploration_budget import exploration_gate as _exploration_gate

    assert _exploration_gate(SimpleNamespace(), "read_file", {}, "x") == "x"
    agent = _agent(_tracker(soft_calls=1, hard_calls=2))
    multimodal = {"_multimodal": True, "content": [{"type": "text", "text": "x"}]}
    assert _exploration_gate(agent, "read_file", {"path": "a.py"}, multimodal) is multimodal
    assert agent._exploration_tracker.snapshot()["calls_since_edit"] == 0


def test_executor_gate_leaves_an_existing_guardrail_refusal_alone():
    from agent.exploration_budget import exploration_gate as _exploration_gate

    refusal = json.dumps({"success": False, "error": "BLOCKED: already read", "guardrail_refusal": True})
    agent = _agent(_tracker(soft_calls=1, hard_calls=1))
    assert _exploration_gate(agent, "read_file", {"path": "pkg/a.py"}, refusal) == refusal
    assert agent._exploration_tracker.snapshot()["calls_since_edit"] == 0


@pytest.mark.parametrize("tool", ["terminal", "todo_list", "memory"])
def test_non_exploration_tools_do_not_spend_the_budget(tool):
    tracker = _tracker(soft_calls=1, hard_calls=1)
    outcome = tracker.observe(tool, {"command": "ls"})
    assert outcome.notice == "" and outcome.blocked is False
    assert tracker.snapshot()["calls_since_edit"] == 0
    assert tracker.snapshot()["edits"] == 0


    @pytest.mark.parametrize("tool", ["patch", "write_file"])
    def test_edit_tools_reset_the_budget(tool):
        tracker = _tracker(soft_calls=1, hard_calls=1)
        tracker.observe("read_file", {"path": "pkg/a.py"})
        tracker.observe(tool, {"path": "pkg/a.py"})
        assert tracker.snapshot()["calls_since_edit"] == 0
        assert tracker.snapshot()["edits"] == 1

    def test_a_failed_patch_does_not_reset_the_budget_or_count_as_an_edit():
        from agent.exploration_budget import exploration_gate as _exploration_gate

        tracker = _tracker(soft_calls=1, hard_calls=2)
        agent = _agent(tracker)
        _exploration_gate(agent, "read_file", {"path": "pkg/a.py"}, '{"content": "x"}')
        _exploration_gate(agent, "patch", {"path": "pkg/a.py"},
                          json.dumps({"success": False, "error": "no match"}))
        snap = tracker.snapshot()
        assert snap["calls_since_edit"] == 1 and snap["edits"] == 0
        # a non-JSON error is not a landed edit either
        _exploration_gate(agent, "patch", {"path": "pkg/a.py"}, "Error executing tool 'patch'")
        assert tracker.snapshot()["edits"] == 0
        # a landed edit still resets everything, through the same seam
        _exploration_gate(agent, "write_file", {"path": "pkg/new.py"}, json.dumps({"success": True}))
        assert tracker.snapshot()["calls_since_edit"] == 0 and tracker.snapshot()["edits"] == 1

    def test_default_budget_never_blocks_and_its_notice_does_not_claim_a_pause():
        tracker = ExplorationTracker()
        for index in range(15):
            out = tracker.observe("search_files", {"pattern": "x", "path": f"pkg/{index}"})
            assert out.blocked is False
        for index in range(15):
            out = tracker.observe("read_file", {"path": "pkg/same.py"})
            assert out.blocked is False and "pauses" not in out.notice


# ── round 3 (hermes_defection.md 2026-12-24, defect 2) ─────────────────────────

    def test_refusal_names_the_files_already_in_context_and_rules_out_terminal_probes():
        from agent.exploration_budget import exploration_gate as _exploration_gate

        tracker = _tracker(soft_calls=2, hard_calls=3)
        for name in ("pkg/a.py", "pkg/b.py", "pkg/c.py"):
            tracker.observe("read_file", {"path": name})
        blocked = tracker.observe("search_files", {"pattern": "foo", "path": "pkg"})
        payload = json.loads(blocked.blocked_result("search_files", budget=tracker.budget))
        assert "pkg/a.py" in payload["error"] and "pkg/c.py" in payload["error"]
        assert "path:line" in payload["error"] and "patch/write_file" in payload["error"]
        assert payload["exploration_budget"]["already_read"] == ["pkg/a.py", "pkg/b.py", "pkg/c.py"]
        assert "NOT an exemption" in payload["hint"] and "python -c" in payload["hint"]

        # through the seam the pointer survives as a guardrail refusal
        agent = _agent(tracker)
        refused = _exploration_gate(agent, "search_files", {"pattern": "x", "path": "pkg"}, '{"matches": []}')
        assert json.loads(refused)["exploration_budget"]["already_read"]
        # a re-read of the oldest path moves it to the end of the pointer list (most recent last)
        tracker.observe("read_file", {"path": "pkg/a.py"})
        assert tracker._pointer_paths()[-1] == "pkg/a.py"


def test_first_edit_delay_notice_fires_at_eight_calls_and_only_before_an_edit():
    from agent.exploration_budget import DEFAULT_FIRST_EDIT_CALLS

    assert DEFAULT_FIRST_EDIT_CALLS == 8
    tracker = _tracker(soft_calls=5, hard_calls=20)
    notices = [tracker.observe("read_file", {"path": f"src/f{i}.py"}).notice for i in range(1, 9)]
    assert all(n == "" for n in notices[:4])          # calls 1-4 stay quiet
    assert "[exploration budget]" in notices[4]       # soft line at 5
    assert notices[5] == "" and notices[6] == ""      # 6-7 add nothing
    assert "no edit yet" in notices[-1] and "8 read/search calls" in notices[-1]
    assert "Terminal probes" in notices[-1]
    # once per budget period, and never for a streak that follows an edit
    assert tracker.observe("read_file", {"path": "src/f9.py"}).notice == ""
    tracker.observe("patch", {"path": "src/f1.py"})
    after_edit = [tracker.observe("read_file", {"path": f"src/g{i}.py"}).notice for i in range(1, 10)]
    assert all("no edit yet" not in n for n in after_edit)
