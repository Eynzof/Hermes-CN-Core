"""Session token ledger & lineage usage breakdown contract (P-084)."""
from __future__ import annotations

import sqlite3

from agent.insights import InsightsEngine
from agent.session_token_ledger import build_session_ledger, format_session_ledger
from hermes_state_usage import session_lineage_ids, session_lineage_usage, session_usage_breakdown
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence_assembly import open_persistence, profile_scope


def _record_usage(store, sid: str, *, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
    store.usage.queue_usage(
        sid,
        UsageDelta(
            tokens=TokenCounts(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
            ),
            api_call_count=1,
            route=BillingRoute(model="m"),
            source="cli",
        ),
    )
    store.usage.flush_usage()


def test_session_lineage_ids_and_usage_breakdown_roll_up_descendants_and_aux(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="root", source="cli", model="m"))
        store.sessions.create(NewSession(session_id="child", source="cli", model="m", parent_session_id="root"))
        store.sessions.create(NewSession(session_id="grand", source="cli", model="m", parent_session_id="child"))
        store.sessions.create(NewSession(session_id="other", source="cli", model="m"))

        assert session_lineage_ids(store, "root") == ["root", "child", "grand"]
        assert session_lineage_ids(store, "missing") == ["missing"]

        _record_usage(store, "root", input_tokens=100, output_tokens=20, cache_read_tokens=50)
        store.usage.record_auxiliary_usage(
            "root", "compression", model="m", tokens=TokenCounts(input_tokens=7, output_tokens=3), api_call_count=1,
        )
        _record_usage(store, "child", input_tokens=40, output_tokens=10)
        _record_usage(store, "grand", input_tokens=10, output_tokens=5)

        usage = session_usage_breakdown(store, "root")
        assert usage["main"]["input_tokens"] == 100
        assert usage["aux"]["compression"]["input_tokens"] == 7
        assert set(usage["children"]) == {"child", "grand"}
        assert usage["total"]["input_tokens"] == 157
        assert usage["total"]["output_tokens"] == 38
        assert usage["total"]["cache_read_tokens"] == 50
        assert usage["total"]["api_calls"] == 4
        assert session_lineage_usage(store, "root") == usage

        own = session_usage_breakdown(store, "root", include_children=False)
        assert own["children"] == {}
        assert own["total"]["input_tokens"] == 107

    from hermes_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as compat_db:
        assert compat_db.session_lineage_ids("root") == ["root", "child", "grand"]
        compat_usage = compat_db.session_usage_breakdown("root")
        assert compat_usage["total"]["input_tokens"] == 157
        assert compat_db.session_lineage_usage("root") == compat_usage


def test_session_token_ledger_joins_verification_evidence_and_renders_in_insights(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="root-1", source="cli", model="m"))
        store.sessions.create(NewSession(session_id="child-1", source="cli", model="m", parent_session_id="root-1"))
        store.messages.append("root-1", NewMessage(role="user", content="fix bug"))
        _record_usage(store, "root-1", input_tokens=100, output_tokens=20, cache_read_tokens=50)
        _record_usage(store, "child-1", input_tokens=50, output_tokens=10)

        # Without verification evidence, tokens_per_verified_success is None.
        ledger_before = build_session_ledger("root-1", persistence=store)
        assert ledger_before.total_tokens == 230
        assert ledger_before.weighted_tokens == 150 + 0.2 * 50 + 4.0 * 30
        assert ledger_before.verified_turns == 0
        assert ledger_before.tokens_per_verified_success is None
        assert "n/a (no verified success)" in format_session_ledger(ledger_before)

        # Seed objective verification evidence for the child session in the lineage.
        ev_db = tmp_path / "verification_evidence.db"
        conn = sqlite3.connect(ev_db)
        try:
            conn.execute(
                """CREATE TABLE verification_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT, root TEXT, status TEXT, kind TEXT, created_at TEXT
                )"""
            )
            conn.execute(
                "INSERT INTO verification_events (session_id, root, status, kind, created_at) VALUES (?, ?, ?, ?, ?)",
                ("child-1", "/repo/a", "passed", "test", "2026-12-25T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        ledger_after = build_session_ledger("root-1", persistence=store)
        assert ledger_after.verified_turns == 1
        assert ledger_after.tokens_per_verified_success == 230.0
        assert ledger_after.outcomes["verified_success"] == 1

        engine = InsightsEngine(None, persistence=store)
        report = engine.generate(days=3650)
        assert report["ledger"] is not None
        assert report["ledger"]["sessions"] == 1
        assert report["ledger"]["total_tokens"] == 230
        assert report["ledger"]["verified_successes"] == 1
        assert report["overview"]["tokens_per_verified_success"] == 230.0
        rendered = engine.format_terminal(report)
        assert "Verified Token Ledger" in rendered
