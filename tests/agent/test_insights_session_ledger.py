"""InsightsEngine: the lineage-aware token ledger block (tokens per verified success).

The report rolls the root session's own main usage, its aux tasks and every descendant
session into one ledger; ``tokens_per_verified_success`` stays ``None`` until a passing
verification event exists (never a self-reported success).
"""

from __future__ import annotations

from agent.insights import InsightsEngine
from hermes_state import SessionDB


def test_insights_session_ledger_rolls_up_child_sessions(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("root-1", "cli", model="m")
        db.create_session("child-1", "cli", model="m", parent_session_id="root-1")
        db.update_token_counts("root-1", input_tokens=100, output_tokens=20, model="m", api_call_count=1)
        db.update_token_counts("child-1", input_tokens=50, output_tokens=10, model="m", api_call_count=1)

        report = InsightsEngine(db).generate(days=3650)
        ledger = report["ledger"]
        assert ledger is not None
        assert ledger["sessions"] == 1  # one root; the child is rolled into it
        assert ledger["total_tokens"] == 180
        assert ledger["main"]["input_tokens"] == 100
        assert ledger["children"]["input_tokens"] == 50
        assert ledger["verified_successes"] == 0
        assert ledger["tokens_per_verified_success"] is None
        assert report["overview"]["tokens_per_verified_success"] is None
    finally:
        db.close()


def test_insights_session_ledger_empty_report_has_no_ledger(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        report = InsightsEngine(db).generate(days=1)
        assert report["empty"] is True
        assert report["ledger"] is None
    finally:
        db.close()
