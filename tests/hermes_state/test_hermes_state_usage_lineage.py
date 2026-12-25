"""hermes_state_usage: lineage-aware usage breakdown (main / aux by task / children / total)."""

from __future__ import annotations

from hermes_state import SessionDB


def _db(tmp_path):
    return SessionDB(db_path=tmp_path / "state.db")


def test_hermes_state_session_lineage_ids_walks_descendants(tmp_path):
    db = _db(tmp_path)
    try:
        db.create_session("root", "cli", model="m")
        db.create_session("child", "cli", model="m", parent_session_id="root")
        db.create_session("grand", "cli", model="m", parent_session_id="child")
        db.create_session("other", "cli", model="m")
        assert db.session_lineage_ids("root") == ["root", "child", "grand"]
        # An unknown id still yields itself (usage rows can outlive the session row).
        assert db.session_lineage_ids("missing") == ["missing"]
    finally:
        db.close()


def test_hermes_state_session_usage_breakdown_splits_main_aux_children(tmp_path):
    db = _db(tmp_path)
    try:
        db.create_session("root", "cli", model="m")
        db.create_session("child", "cli", model="m", parent_session_id="root")
        db.update_token_counts("root", input_tokens=100, output_tokens=20, model="m", api_call_count=1)
        db.update_token_counts("root", input_tokens=7, output_tokens=3, model="m", api_call_count=1, task="compression")
        db.update_token_counts("child", input_tokens=50, output_tokens=10, model="m", api_call_count=1)

        usage = db.session_usage_breakdown("root")
        assert usage["main"]["input_tokens"] == 100
        assert usage["aux"]["compression"]["input_tokens"] == 7
        assert list(usage["children"]) == ["child"]
        assert usage["children"]["child"]["input_tokens"] == 50
        assert usage["total"]["input_tokens"] == 157
        assert usage["total"]["output_tokens"] == 33
        assert usage["total"]["api_calls"] == 3

        own = db.session_usage_breakdown("root", include_children=False)
        assert own["children"] == {}
        assert own["total"]["input_tokens"] == 107
        assert db.session_lineage_usage("root") == usage
    finally:
        db.close()


def test_hermes_state_session_usage_breakdown_empty_id_is_zeroed(tmp_path):
    db = _db(tmp_path)
    try:
        usage = db.session_usage_breakdown("")
        assert usage["total"]["input_tokens"] == 0
        assert usage["aux"] == {} and usage["children"] == {}
    finally:
        db.close()
