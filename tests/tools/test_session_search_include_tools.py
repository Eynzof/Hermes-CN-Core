"""session_search include_tools + one-hop child-session pointer drill-down (P-179)."""
from __future__ import annotations

import json

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools.registry import registry
from tools.session_search_tool import session_search


def _store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = open_persistence(profile_scope())
    store.ready()
    return store


def test_include_tools_true_returns_tool_role_hit_default_excludes(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    try:
        seed_session(store, "s_tool", "cli")
        seed_messages(
            store,
            "s_tool",
            {"role": "user", "content": "please inspect the output"},
            {"role": "assistant", "content": "running the command"},
            {
                "role": "tool",
                "content": "toolneedle unique-output line",
                "tool_call_id": "call_1",
                "tool_name": "terminal",
            },
        )
        default = json.loads(session_search(query="toolneedle", persistence=store))
        assert default.get("results") == []

        with_tools = json.loads(session_search(query="toolneedle", persistence=store, include_tools=True))
        assert with_tools.get("results")
        assert any(r.get("session_id") == "s_tool" for r in with_tools["results"])

        # Same contract via registry dispatch (verifying schema + handler plumbing).
        dispatched = json.loads(
            registry.dispatch("session_search", {"query": "toolneedle", "include_tools": True})
        )
        assert any(r.get("session_id") == "s_tool" for r in dispatched.get("results") or [])
    finally:
        store.close()


def test_child_session_pointer_resolves_one_hop_and_caps_hits(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    try:
        parent_id = "20260101_000000_parent"
        child_id = "20260101_000001_child"
        grandchild_id = "20260101_000002_grand"

        seed_session(store, parent_id, "cli")
        seed_messages(
            store,
            parent_id,
            {
                "role": "user",
                "content": f'delegation done parentneedle <task-report session_id="{child_id}">child report</task-report>',
            },
            {"role": "assistant", "content": "noted the parent result"},
        )

        seed_session(store, child_id, "subagent", parent_session_id=parent_id)
        seed_messages(
            store,
            child_id,
            {
                "role": "assistant",
                "content": (
                    f'parentneedle details live only in the child session '
                    f'<task-report session_id="{grandchild_id}">grandchild</task-report>'
                ),
            },
        )

        seed_session(store, grandchild_id, "subagent", parent_session_id=child_id)
        seed_messages(
            store,
            grandchild_id,
            {"role": "assistant", "content": "parentneedle grandchild details must not be followed automatically"},
        )

        out = json.loads(session_search(query="parentneedle", persistence=store, limit=3))
        sids = [r.get("session_id") for r in out.get("results") or []]
        assert parent_id in sids
        assert child_id in sids
        # Strictly one hop: grandchild pointer inside the child result is NOT followed.
        assert grandchild_id not in sids
        assert len(sids) <= 3

        # Direct child session_id query resolves even when hidden from default interactive discovery.
        direct = json.loads(session_search(query=child_id, persistence=store, limit=3))
        assert any(r.get("session_id") == child_id for r in direct.get("results") or [])

        # Ordinary query with no pointer returns empty on miss.
        other = json.loads(session_search(query="no-such-token-anywhere", persistence=store))
        assert other.get("results") == []
    finally:
        store.close()
