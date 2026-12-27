"""Exploration-budget contract (P-093 / P-102 / P-105 / P-109 + E1 wording).

Verifies defaults (5/10/2/2/6, ``hard_gate=False``), E1 soft-notice wording
compatible with read-only Q&A / investigation tasks, already-read ``path:line``
tracking, failed patches not resetting the budget, and the wide-read (>8000
chars) advisory hint naming ``offset=/limit=120``.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from agent.exploration_budget import (
    DEFAULT_FIRST_EDIT_CALLS,
    ExplorationBudget,
    ExplorationTracker,
    exploration_gate,
)


def _agent(tracker):
    return SimpleNamespace(_exploration_tracker=tracker)


def _tracker(**budget):
    base = dict(
        enabled=True,
        soft_calls=3,
        hard_calls=5,
        search_repeat_limit=99,
        file_read_repeat_limit=99,
        reads_per_dir_limit=99,
        hard_gate=True,
    )
    base.update(budget)
    return ExplorationTracker(ExplorationBudget(**base))


def test_defaults_match_config_and_hard_gate_is_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    section = DEFAULT_CONFIG["exploration_budget"]
    defaults = ExplorationBudget()
    assert defaults.enabled is True
    assert defaults.soft_calls == 5
    assert defaults.hard_calls == 10
    assert defaults.search_repeat_limit == 2
    assert defaults.file_read_repeat_limit == 2
    assert defaults.reads_per_dir_limit == 6
    assert defaults.hard_gate is False
    for key in (
        "enabled",
        "soft_calls",
        "hard_calls",
        "search_repeat_limit",
        "file_read_repeat_limit",
        "reads_per_dir_limit",
        "hard_gate",
    ):
        assert section[key] == getattr(defaults, key)


def test_e1_soft_notice_is_compatible_with_readonly_qa_and_default_never_blocks():
    tracker = ExplorationTracker()
    notices = []
    for i in range(1, 13):
        out = tracker.observe("read_file", {"path": f"src/f{i}.py", "offset": 1})
        assert out.blocked is False
        assert "pauses" not in out.notice
        if out.notice:
            notices.append((i, out.notice))

    assert any(i == 5 for i, _ in notices)
    soft_text = dict(notices)[5].lower()
    assert "[exploration budget]" in soft_text
    # E1 requirement: compatible with read-only Q&A / investigation tasks, not blindly demanding edits.
    assert "read-only" in soft_text or "answer" in soft_text or "summarize" in soft_text

    assert DEFAULT_FIRST_EDIT_CALLS == 8
    assert any(i == 8 for i, _ in notices)
    first_edit_text = dict(notices)[8].lower()
    assert "read-only" in first_edit_text or "answer" in first_edit_text


def test_failed_patch_does_not_reset_budget_but_landed_edit_does():
    tracker = _tracker(soft_calls=2, hard_calls=3)
    agent = _agent(tracker)
    exploration_gate(agent, "read_file", {"path": "pkg/a.py"}, '{"content": "x"}')
    exploration_gate(agent, "patch", {"path": "pkg/a.py"}, json.dumps({"success": False, "error": "no match"}))
    assert tracker.snapshot()["calls_since_edit"] == 1 and tracker.snapshot()["edits"] == 0

    exploration_gate(agent, "patch", {"path": "pkg/a.py"}, "Error executing tool 'patch'")
    assert tracker.snapshot()["calls_since_edit"] == 1 and tracker.snapshot()["edits"] == 0

    exploration_gate(agent, "write_file", {"path": "pkg/new.py"}, json.dumps({"success": True}))
    assert tracker.snapshot()["calls_since_edit"] == 0 and tracker.snapshot()["edits"] == 1


def test_hard_gate_opt_in_records_already_read_path_line_and_allows_fresh_path():
    tracker = _tracker(soft_calls=2, hard_calls=3, hard_gate=True)
    tracker.observe("read_file", {"path": "pkg/a.py", "offset": 42})
    tracker.observe("read_file", {"path": "pkg/b.py", "offset": 1})
    tracker.observe("read_file", {"path": "pkg/c.py", "offset": 120})

    blocked = tracker.observe("search_files", {"pattern": "foo", "path": "pkg"})
    assert blocked.blocked is True and blocked.calls_since_edit == 3
    payload = json.loads(blocked.blocked_result("search_files", budget=tracker.budget))
    assert payload["guardrail_refusal"] is True
    assert "pkg/a.py:42" in payload["exploration_budget"]["already_read"]
    assert "pkg/c.py:120" in payload["exploration_budget"]["already_read"]
    assert "path:line" in payload["error"]

    # Repeated read of an already-read file is refused under hard_gate, but a fresh path stays readable.
    assert tracker.observe("read_file", {"path": "pkg/c.py", "offset": 120}).blocked is True
    assert tracker.observe("read_file", {"path": "pkg/d.py", "offset": 1}).blocked is False


def test_wide_read_over_8000_chars_carries_offset_limit_120_hint(tmp_path):
    from tools.builtin.files.tool import read_file_tool

    target = tmp_path / "big.py"
    # 300 lines of ~50 chars each (~15,000 chars total); reading first 200 lines exceeds 8,000 chars
    # while leaving lines 201-300 unread.
    target.write_text("\n".join(f"line_{i:04d} = " + ("x" * 40) for i in range(1, 301)), encoding="utf-8")

    raw = read_file_tool(str(target), offset=1, limit=200, task_id="wide-read-test")
    data = json.loads(raw)
    hint = data.get("_hint", "")
    assert "offset=201" in hint and "limit=120" in hint


def test_disjoint_paged_reads_do_not_trigger_repeat_notice_while_exact_repeat_does():
    tracker = ExplorationTracker()
    agent = _agent(tracker)

    first = exploration_gate(agent, "read_file", {"path": "src/a.py", "offset": 1, "limit": 300}, "page-1")
    second = exploration_gate(agent, "read_file", {"path": "src/a.py", "offset": 500, "limit": 300}, "page-2")
    third = exploration_gate(agent, "read_file", {"path": "src/a.py", "offset": 800, "limit": 200}, "page-3")

    assert first == "page-1"
    assert second == "page-2"
    assert third == "page-3"
    assert tracker.snapshot()["calls_since_edit"] == 3
    assert tracker.snapshot()["reads_by_file"]["src/a.py"] == 3

    # Exact repeat of an already-read page triggers one neutral notice and preserves original prefix.
    repeat = exploration_gate(agent, "read_file", {"path": "src/a.py", "offset": 1, "limit": 300}, "page-1-again")
    assert repeat.startswith("page-1-again\n\n")
    assert "[exploration budget]" in repeat
    assert "src/a.py" in repeat
    assert "already in context" not in repeat.lower()
    assert "stop broad reading" not in repeat.lower()
    assert "Check which evidence is still missing." in repeat

    # One-shot per file: another overlapping read does not emit a duplicate file-repeat notice.
    again = tracker.observe("read_file", {"path": "src/a.py", "offset": 100, "limit": 100})
    assert "src/a.py" not in again.notice


def test_unbounded_or_non_positive_read_bounds_stay_conservative_and_neutral():
    tracker = ExplorationTracker()
    # Unspecified limit or negative tail offset cannot prove disjoint coverage.
    assert tracker.observe("read_file", {"path": "src/u.py", "offset": 1}).notice == ""
    second = tracker.observe("read_file", {"path": "src/u.py", "offset": 500, "limit": 100})
    assert "src/u.py" in second.notice
    assert "already in context" not in second.notice.lower()
    assert "Check which evidence is still missing." in second.notice

    tracker_tail = ExplorationTracker()
    assert tracker_tail.observe("read_file", {"path": "src/t.py", "offset": -50, "limit": 50}).notice == ""
    second_tail = tracker_tail.observe("read_file", {"path": "src/t.py", "offset": 1, "limit": 50})
    assert "src/t.py" in second_tail.notice


def test_same_directory_changed_search_queries_do_not_trigger_false_repeat_notice():
    tracker = ExplorationTracker()

    assert tracker.observe("search_files", {"path": "src", "pattern": "alpha"}).notice == ""
    assert tracker.observe("search_files", {"path": "src", "pattern": "beta"}).notice == ""
    assert tracker.observe("search_files", {"path": "src", "pattern": "alpha", "target": "files"}).notice == ""
    assert tracker.observe("search_files", {"path": "src", "pattern": "alpha", "file_glob": "*.py"}).notice == ""
    fifth = tracker.observe("search_files", {"path": "src", "pattern": "alpha", "offset": 50})
    assert "Repeated search" not in fifth.notice
    assert "5 read/search calls" in fifth.notice

    # Separate tracker for query alias + exact repeat check below soft threshold.
    t2 = ExplorationTracker()
    assert t2.observe("search_files", {"path": "src", "query": "first"}).notice == ""
    assert t2.observe("search_files", {"path": "src", "query": "second"}).notice == ""
    dup = t2.observe("search_files", {"path": "src", "query": "first"})
    assert "[exploration budget]" in dup.notice
    assert "Repeated search #2" in dup.notice
    assert "already in context" not in dup.notice.lower()
    assert "Check which evidence is still missing." in dup.notice


def test_six_files_in_one_directory_and_cross_directory_5_8_thresholds():
    dir_tracker = ExplorationTracker()
    dir_notices = {}
    for idx in range(1, 7):
        obs = dir_tracker.observe("read_file", {"path": f"pkg/f{idx}.py", "offset": 1, "limit": 100})
        if obs.notice:
            dir_notices[idx] = obs.notice
    assert 5 in dir_notices
    assert 6 in dir_notices
    assert "6 read_file calls in pkg" in dir_notices[6]
    assert "already in context" not in dir_notices[6].lower()

    cross_tracker = ExplorationTracker()
    cross_notices = {}
    for idx in range(1, 9):
        obs = cross_tracker.observe("read_file", {"path": f"dir{idx}/f.py", "offset": 1, "limit": 100})
        if obs.notice:
            cross_notices[idx] = obs.notice
    assert set(cross_notices) == {5, 8}
    for text in cross_notices.values():
        lowered = text.lower()
        assert "already in context" not in lowered
        assert "stop broad reading" not in lowered
        assert "check which evidence is still missing." in lowered


def test_hard_gate_10_11_boundary_both_ways():
    # Default hard_gate=False allows calls 10 and 11 (search and repeat read).
    soft_tracker = ExplorationTracker()
    for idx in range(1, 11):
        obs = soft_tracker.observe("read_file", {"path": f"d{idx}/a.py", "offset": 1, "limit": 50})
        assert obs.blocked is False
    assert soft_tracker.observe("search_files", {"path": "d1", "pattern": "x"}).blocked is False
    assert soft_tracker.observe("read_file", {"path": "d1/a.py", "offset": 200, "limit": 50}).blocked is False

    # Opt-in hard_gate=True allows call 10, then at call 11 blocks search and already-read path while allowing fresh path.
    hard_tracker = ExplorationTracker(ExplorationBudget(hard_gate=True))
    for idx in range(1, 11):
        obs = hard_tracker.observe("read_file", {"path": f"d{idx}/a.py", "offset": 1, "limit": 50})
        assert obs.blocked is False
    assert hard_tracker.snapshot()["calls_since_edit"] == 10
    assert hard_tracker.observe("search_files", {"path": "d1", "pattern": "x"}).blocked is True
    assert hard_tracker.observe("read_file", {"path": "d1/a.py", "offset": 200, "limit": 50}).blocked is True
    fresh = hard_tracker.observe("read_file", {"path": "d11/fresh.py", "offset": 1, "limit": 50})
    assert fresh.blocked is False
    assert hard_tracker.snapshot()["calls_since_edit"] == 11


def test_terminal_errors_guardrail_refusals_and_warm_agent_across_turns():
    tracker = ExplorationTracker()
    agent = _agent(tracker)

    # Terminal calls never increment exploration counters.
    assert exploration_gate(agent, "terminal", {"command": "ls"}, "ok") == "ok"
    assert tracker.snapshot()["calls_since_edit"] == 0

    # Prior guardrail refusals bypass exploration tracking entirely.
    refusal = json.dumps({"success": False, "guardrail_refusal": True, "error": "blocked"})
    assert exploration_gate(agent, "read_file", {"path": "src/x.py", "offset": 1, "limit": 50}, refusal) == refusal
    assert tracker.snapshot()["calls_since_edit"] == 0

    # Ordinary tool error strings still count and keep their exact original prefix when a notice appends.
    for idx in range(1, 5):
        out = exploration_gate(agent, "read_file", {"path": f"t1/f{idx}.py", "offset": 1, "limit": 50}, f"ok-{idx}")
        assert out == f"ok-{idx}"
    # Warm agent next turn continues from count=4 -> call 5 triggers soft notice while preserving error prefix.
    err_prefix = "Error executing tool 'read_file': permission denied"
    fifth = exploration_gate(agent, "read_file", {"path": "t2/f5.py", "offset": 1, "limit": 50}, err_prefix)
    assert fifth.startswith(err_prefix + "\n\n")
    assert "[exploration budget]" in fifth
    assert tracker.snapshot()["calls_since_edit"] == 5

    # After a landed edit, streak resets and later 8 reads do not re-fire the first-edit notice.
    exploration_gate(agent, "patch", {"path": "t1/f1.py"}, json.dumps({"success": True}))
    assert tracker.snapshot()["calls_since_edit"] == 0
    assert tracker.snapshot()["edits"] == 1
    post_edit_notices = {}
    for idx in range(1, 9):
        obs = tracker.observe("read_file", {"path": f"post{idx}/f.py", "offset": 1, "limit": 50})
        if obs.notice:
            post_edit_notices[idx] = obs.notice
    assert set(post_edit_notices) == {5}
