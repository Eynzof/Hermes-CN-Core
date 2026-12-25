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
