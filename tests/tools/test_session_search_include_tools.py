"""session_search include_tools + child-session pointer drill-down (P-078)."""
from __future__ import annotations

import json

from hermes_state import SessionDB
from tools.session_search_tool import session_search


def _db(tmp_path):
    return SessionDB(tmp_path / "state.db")


def test_include_tools_true_returns_tool_role_hit_default_excludes(tmp_path):
    db = _db(tmp_path)
    try:
        db.create_session("s_tool", source="cli")
        db.append_message("s_tool", role="user", content="please inspect the output")
        db.append_message("s_tool", role="assistant", content="running the command")
        db.append_message("s_tool", role="tool", content="toolneedle unique-output line",
                          tool_call_id="call_1", tool_name="terminal")
        default = json.loads(session_search(query="toolneedle", db=db))
        assert default.get("results") == []
        with_tools = json.loads(session_search(query="toolneedle", db=db, include_tools=True))
        assert with_tools.get("results")
        assert any(r.get("session_id") == "s_tool" for r in with_tools["results"])
    finally:
        db.close()


def test_child_session_pointer_resolves_one_hop_and_caps_hits(tmp_path):
    db = _db(tmp_path)
    try:
        parent_id = "20260101_000000_parent"
        child_id = "20260101_000001_child"
        db.create_session(parent_id, source="cli")
        db.append_message(
            parent_id, role="user",
            content='delegation done parentneedle <task-report session_id="' + child_id + '">child report</task-report>')
        db.append_message(parent_id, role="assistant", content="noted the parent result")
        db.create_session(child_id, source="subagent", parent_session_id=parent_id)
        db.append_message(child_id, role="assistant", content="parentneedle details live only in the child session")

        out = json.loads(session_search(query="parentneedle", db=db, limit=3))
        sids = [r.get("session_id") for r in out.get("results") or []]
        assert parent_id in sids
        assert child_id in sids
        assert len(sids) <= 3
        # Default behavior with no pointer: ordinary query returns only interactive sessions.
        other = json.loads(session_search(query="no-such-token-anywhere", db=db))
        assert other.get("results") == []
    finally:
        db.close()
