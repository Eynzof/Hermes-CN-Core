"""Turn-boundary completion-report ordering/rendering (Stage 3 / M6a, analyze.md §M6.3).

The gateway and TUI delivery paths put completion reports into one ordered state block; the pure
helpers here pin the contract: awaiting_human / failed / review_failed first, then completed, then
running; dedupe by delegation id with the newest state winning; one-line entries and an explicit
truncation marker.
"""
from __future__ import annotations

import pytest

from gateway.run_notifications_batch import (
    ReportBatcher, event_status, order_events, order_pairs, render_state_block,
)


def _evt(delegation_id, status="completed", **extra):
    return {"type": "async_delegation", "delegation_id": delegation_id, "status": status,
            "summary": f"summary of {delegation_id}", **extra}


def test_event_status_classifies_the_ordered_states():
    assert event_status({"status": "completed"}) == "completed"
    assert event_status({"status": "error", "error": "boom"}) == "failed"
    assert event_status({"status": "running", "task_failure_notice": True}) == "failed"
    assert event_status({"status": "running", "awaiting_human": True}) == "awaiting_human"
    assert event_status({"status": "running", "review_failed": True}) == "review_failed"
    assert event_status({"status": "completed", "results": [{"status": "error"}]}) == "failed"
    assert event_status({"status": "completed", "results": [{"status": "completed"}]}) == "completed"


def test_order_pairs_puts_attention_states_first_and_completed_before_running():
    pairs = [
        (_evt("d-run", "running"), "still running"),
        (_evt("d-done", "completed"), "done"),
        (_evt("d-review", "completed", review_failed=True), "review failed"),
        (_evt("d-wait", "running", awaiting_human=True), "waiting for login"),
        (_evt("d-fail", "error"), "failed"),
    ]
    ordered = order_pairs(pairs)
    assert [evt["delegation_id"] for evt, _text in ordered] == [
        "d-review", "d-wait", "d-fail", "d-done", "d-run"]


def test_order_pairs_dedupes_by_delegation_id_keeping_the_latest_state():
    pairs = [
        (_evt("d-1", "running"), "started"),
        (_evt("d-1", "completed"), "finished"),
        (_evt("d-2", "completed"), "other"),
    ]
    ordered = order_pairs(pairs)
    by_id = {evt["delegation_id"]: (evt["status"], text) for evt, text in ordered}
    assert by_id["d-1"] == ("completed", "finished")
    assert len(ordered) == 2


def test_order_events_accepts_bare_events_and_keeps_in_group_order():
    ordered = order_events([_evt("a", "completed"), _evt("b", "completed"), _evt("c", "running")])
    assert [e["delegation_id"] for e in ordered] == ["a", "b", "c"]


def test_render_state_block_is_one_ordered_consolidated_block():
    block = render_state_block([
        (_evt("d-done", "completed"), "finished cleanly"),
        (_evt("d-wait", "running", awaiting_human=True), "needs a login code"),
    ])
    lines = block.splitlines()
    assert lines[0].startswith("[IMPORTANT: 2 background report(s) for this session.")
    assert lines[1].startswith("- [awaiting_human] d-wait:") and "needs a login code" in lines[1]
    assert lines[2].startswith("- [completed] d-done:") and "finished cleanly" in lines[2]


def test_render_state_block_normalizes_whitespace_and_truncates_long_bodies():
    long_text = "word " * 500
    block = render_state_block([(_evt("d-1", "completed"), "  multi\nline\tbody " + long_text)])
    body_line = block.splitlines()[1]
    assert "\n" not in body_line and "\t" not in body_line
    assert "  multi" not in body_line  # collapsed to single spaces
    assert body_line.endswith("…") and len(body_line) < 1400


def test_render_state_block_returns_empty_for_no_items():
    assert render_state_block([]) == ""
    assert render_state_block([_evt("only", "completed")])  # bare events fall back to their summary


def test_report_batcher_holds_events_until_the_window_elapses():
    batcher = ReportBatcher(window_seconds=60.0)
    batcher.add(_evt("d-1", "completed"), "one", now=100.0)
    batcher.add(_evt("d-2", "running", awaiting_human=True), "two", now=130.0)
    assert batcher.pending_count() == 2
    assert batcher.due(now=159.0) is False
    assert batcher.take_due(now=159.0) == []
    due = batcher.take_due(now=160.0)
    # Attention states first, and the pending buffer drains in one delivery.
    assert [evt["delegation_id"] for evt, _text in due] == ["d-2", "d-1"]
    assert batcher.pending_count() == 0
    assert batcher.take_due(now=1000.0) == []


def test_report_batcher_disabled_window_delivers_immediately():
    batcher = ReportBatcher(window_seconds=0.0)
    batcher.add(_evt("d-1", "completed"), "one", now=5.0)
    assert batcher.take_due(now=5.0)
