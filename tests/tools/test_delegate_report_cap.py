"""Coordinator report cap and 50/50 head/tail trimming (Stage 3 / M6a, analyze.md §M6.3)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tools import delegate_tool_results as dtr

_MID = "\n\n[... middle omitted — see footer ...]\n\n"
_FOOT = "\n" + "─" * 8 + " [SUMMARY TRUNCATED] "


def _split_trimmed(text: str):
    """``(head, tail, footer)`` of one head_tail_with_footer() output."""
    head, _, rest = text.partition(_MID)
    tail, _, footer = rest.partition(_FOOT)
    return head, tail, footer


def _patch_config(monkeypatch, **overrides):
    cfg = {"max_summary_chars": 24000, "coordinator_max_summary_tokens": 4000, "report_head_tail_ratio": 0.5}
    cfg.update(overrides)
    monkeypatch.setattr("tools.delegate_tool._load_config", lambda: cfg)
    monkeypatch.setattr(dtr, "_parent_summary_char_budget", lambda *a, **k: None)
    return cfg


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _patch_config(monkeypatch)
    yield tmp_path


def _lines(n: int, prefix: str = "row") -> str:
    return "".join(f"{prefix}-{i:04d} " + ("x" * 40) + "\n" for i in range(n))


def test_head_tail_with_footer_50_50_split_carries_session_id_and_spill_pointer():
    summary = "HEADLINE\n" + _lines(400) + "TAILMARK"
    text = dtr.head_tail_with_footer(summary, 1000, "/cache/spill.txt", head_ratio=0.5, session_id="sess-123")
    head, tail, footer = _split_trimmed(text)
    assert head.startswith("HEADLINE")
    assert tail.endswith("TAILMARK")
    # 50/50: each half gets ~500 chars of the 1,000-char window (line-snapped, never over).
    assert len(head) <= 500 and len(tail) <= 500
    assert abs(len(head) - len(tail)) <= 60
    assert "Showing " in footer and "(head) + " in footer and "(tail)" in footer
    assert "Child session id: sess-123" in footer
    assert "Full subagent output saved to: /cache/spill.txt" in footer
    assert 'read_file path="/cache/spill.txt"' in footer


def test_default_split_remains_75_25_for_non_coordinator_callers():
    summary = _lines(400) + "TAILMARK"
    text = dtr.head_tail_with_footer(summary, 1000, "/cache/spill.txt")
    head, tail, _footer = _split_trimmed(text)
    assert len(head) > len(tail)  # head is the larger half (75/25)
    assert "Child session id:" not in text


def test_apply_summary_budget_caps_coordinator_reports_at_4000_tokens_and_tags_child():
    summary = "BEGIN\n" + _lines(1200) + "ENDMARK"
    results = [{"task_index": 0, "summary": summary}]
    child = SimpleNamespace(session_id="child-abc")
    parent = SimpleNamespace(role="coordinator", request_overrides=None)
    dtr._apply_summary_budget(results, parent, [(0, {"goal": "g"}, child)])
    entry = results[0]
    assert entry["summary_truncated"] is True
    assert entry["child_session_id"] == "child-abc"
    assert entry["summary_full_path"]
    text = entry["summary"]
    assert "Child session id: child-abc" in text
    assert "Full subagent output saved to:" in text
    assert "BEGIN" in text and "ENDMARK" in text
    assert len(text) < len(summary)  # 16,000-char cap (4000 tokens x 4) trimmed the 60k summary
    head, _, _ = text.partition("\n\n[... middle omitted — see footer ...]\n\n")
    assert len(head) <= 8000 + 80  # 50/50, line-snapped


def test_apply_summary_budget_keeps_static_ceiling_and_75_25_for_solo_parents():
    summary = "BEGIN\n" + _lines(1200) + "ENDMARK"
    results = [{"task_index": 0, "summary": summary}]
    child = SimpleNamespace(session_id="child-abc")
    parent = SimpleNamespace(request_overrides=None)
    dtr._apply_summary_budget(results, parent, [(0, {"goal": "g"}, child)])
    entry = results[0]
    assert entry["summary_truncated"] is True
    assert "child_session_id" not in entry
    assert "Child session id:" not in entry["summary"]
    head, tail, _footer = _split_trimmed(entry["summary"])
    assert len(head) <= 18000 and len(head) > len(tail)  # 75/25 of the 24,000-char static ceiling


def test_coordinator_ceiling_disabled_keeps_the_static_cap(monkeypatch):
    _patch_config(monkeypatch, coordinator_max_summary_tokens=0)
    summary = "BEGIN\n" + _lines(1200) + "ENDMARK"
    results = [{"task_index": 0, "summary": summary}]
    parent = SimpleNamespace(role="coordinator", request_overrides=None)
    dtr._apply_summary_budget(results, parent, [(0, {"goal": "g"}, SimpleNamespace(session_id="child-abc"))])
    entry = results[0]
    assert entry["summary_truncated"] is True
    head, _, _ = entry["summary"].partition("\n\n[... middle omitted — see footer ...]\n\n")
    assert len(head) <= 18000  # 75/25 of the 24,000-char static ceiling, no 4k-token ceiling


def test_coordinator_ceiling_is_configured_tokens_times_four(monkeypatch):
    _patch_config(monkeypatch, coordinator_max_summary_tokens=100)
    summary = _lines(400) + "ENDMARK"
    results = [{"task_index": 0, "summary": summary}]
    parent = SimpleNamespace(role="coordinator", request_overrides=None)
    dtr._apply_summary_budget(results, parent, [(0, {"goal": "g"}, SimpleNamespace(session_id="child-abc"))])
    entry = results[0]
    assert entry["summary_truncated"] is True
    head, _, _ = entry["summary"].partition("\n\n[... middle omitted — see footer ...]\n\n")
    assert len(head) <= 200 + 60  # 100 tokens x 4 chars = 400 chars, 50/50
