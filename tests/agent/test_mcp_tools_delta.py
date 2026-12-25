"""Behavior contracts for compaction-window tools[] freeze and MCP delta notices (P-169)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def _tool_def(name: str, desc: str = "Does work.", props: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props or {},
                "required": required or [],
            },
        },
    }


def test_freeze_window_captures_snapshot_and_stages_bridge_delta(monkeypatch):
    from agent.mcp_tools_delta import (
        freeze_window_tools,
        is_window_frozen,
        stage_tools_index_note,
        unfreeze_window_tools,
    )
    from agent.turn_context import consume_mcp_tools_note

    monkeypatch.setattr("agent.mcp_tools_delta.freeze_per_compaction_window_enabled", lambda: True)
    agent = SimpleNamespace(
        session_id="sess-1",
        tools=[_tool_def("terminal"), _tool_def("tool_search"), _tool_def("tool_call"), _tool_def("mcp__a__one")],
        valid_tool_names={"terminal", "tool_search", "tool_call", "mcp__a__one"},
    )
    assert freeze_window_tools(agent) is True
    assert is_window_frozen(agent) is True
    # Idempotent inside the same window.
    assert freeze_window_tools(agent) is False

    live = [
        _tool_def("terminal"),
        _tool_def("tool_search"),
        _tool_def("tool_call"),
        _tool_def("mcp__b__two", "New tool."),
    ]
    assert stage_tools_index_note(agent, live) is True
    note = consume_mcp_tools_note(agent)
    assert "mcp__b__two" in note
    assert "mcp__a__one" in note
    assert "tool_search" in note
    # Deduped when nothing changed further.
    assert stage_tools_index_note(agent, live) is False
    assert consume_mcp_tools_note(agent) == ""

    # Reverting back to the original snapshot announces accurate again.
    assert stage_tools_index_note(agent, agent.tools) is True
    revert_note = consume_mcp_tools_note(agent)
    assert "accurate again" in revert_note

    unfreeze_window_tools(agent)
    assert is_window_frozen(agent) is False


def test_eager_mode_delta_note_renders_compact_signatures_and_tracks_window_added(monkeypatch):
    from agent.mcp_tools_delta import freeze_window_tools, stage_tools_index_note
    from agent.turn_context import consume_mcp_tools_note

    monkeypatch.setattr("agent.mcp_tools_delta.freeze_per_compaction_window_enabled", lambda: True)
    agent = SimpleNamespace(
        session_id="sess-eager",
        tools=[_tool_def("terminal")],
        valid_tool_names={"terminal"},
    )
    assert freeze_window_tools(agent, bridge_active=False) is True

    live = [
        _tool_def("terminal"),
        _tool_def("mcp__db__query", "Run a read-only SQL query.", props={"sql": {"type": "string"}}, required=["sql"]),
    ]
    assert stage_tools_index_note(agent, live) is True
    note = consume_mcp_tools_note(agent)
    assert "mcp__db__query(sql: str)" in note
    assert "tool_search" not in note
    assert "mcp__db__query" in agent._window_added_tools


def test_refresh_agent_mcp_tools_freezes_prefix_mid_window_and_unfreezes_on_reload(monkeypatch):
    from agent.mcp_tools_delta import freeze_window_tools, is_window_frozen
    from agent.system_prompt import invalidate_system_prompt
    from agent.tool_snapshot import refresh_agent_mcp_tools
    from agent.turn_context import consume_mcp_tools_note

    monkeypatch.setattr("agent.mcp_tools_delta.freeze_per_compaction_window_enabled", lambda: True)
    initial_defs = [_tool_def("terminal"), _tool_def("read_file")]
    updated_defs = [_tool_def("terminal"), _tool_def("read_file"), _tool_def("mcp__late__ping", "Ping server.")]

    monkeypatch.setattr("tools.schemas.get_tool_definitions", lambda **_kw: list(updated_defs))
    monkeypatch.setattr("agent.tool_snapshot.persist_agent_tool_names", lambda _agent: None)

    agent = SimpleNamespace(
        session_id="sess-refresh",
        tools=list(initial_defs),
        valid_tool_names={"terminal", "read_file"},
        enabled_toolsets=None,
        disabled_toolsets=None,
        platform="cli",
        _memory_store=None,
        _cached_system_prompt="cached",
        _cached_system_prompt_static="static",
    )
    freeze_window_tools(agent, bridge_active=False)

    # Mid-window preserve_prefix refresh keeps agent.tools frozen and stages a note.
    added = refresh_agent_mcp_tools(agent, preserve_prefix=True)
    assert added == set()
    assert [t["function"]["name"] for t in agent.tools] == ["terminal", "read_file"]
    note = consume_mcp_tools_note(agent)
    assert "mcp__late__ping" in note

    # invalidate_system_prompt unfreezes the window (compaction / model switch).
    invalidate_system_prompt(agent)
    assert is_window_frozen(agent) is False

    # Re-freeze, then explicit reload (preserve_prefix=False) unfreezes and publishes.
    freeze_window_tools(agent, bridge_active=False)
    added_reload = refresh_agent_mcp_tools(agent, preserve_prefix=False)
    assert is_window_frozen(agent) is False
    assert "mcp__late__ping" in added_reload
    assert "mcp__late__ping" in agent.valid_tool_names


def test_removed_frozen_window_tool_returns_non_strike_unavailable_error(monkeypatch):
    from agent.mcp_tools_delta import freeze_window_tools
    from agent.turn_tool_validation import validate_tool_calls

    monkeypatch.setattr("agent.mcp_tools_delta.freeze_per_compaction_window_enabled", lambda: True)
    agent = SimpleNamespace(
        session_id="sess-removed",
        tools=[_tool_def("terminal"), _tool_def("mcp__gone__op")],
        valid_tool_names={"terminal", "mcp__gone__op"},
        _invalid_tool_retries=0,
        _invalid_json_retries=0,
        log_prefix="",
        _uniquify_tool_call_ids=lambda _tcs, taken=None: None,
        _repair_tool_call=lambda _name: None,
        _vprint=lambda *a, **kw: None,
        _buffer_vprint=lambda *a, **kw: None,
        _build_assistant_message=lambda msg, fr: {"role": "assistant", "tool_calls": []},
    )
    monkeypatch.setattr("tools.registry.registry.get_all_tool_names", lambda: ["terminal", "mcp__gone__op"])
    freeze_window_tools(agent, bridge_active=False)
    # Registry no longer contains mcp__gone__op.
    monkeypatch.setattr("tools.registry.registry.get_all_tool_names", lambda: ["terminal"])

    tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="mcp__gone__op", arguments="{}"),
    )
    assistant_msg = SimpleNamespace(tool_calls=[tc], provider_data=None)
    messages: list[dict] = []

    verdict = validate_tool_calls(
        agent, assistant_msg, "tool_calls",
        messages=messages, conversation_history=[], api_call_count=1, effective_task_id="t1",
    )
    assert verdict.action == "continue"
    assert agent._invalid_tool_retries == 0
    tool_rows = [m for m in messages if m.get("role") == "tool"]
    assert len(tool_rows) == 1
    payload = json.loads(tool_rows[0]["content"])
    assert "unavailable" in payload["error"].lower()


def test_bridge_and_non_registry_tools_stay_available_after_window_freeze(monkeypatch):
    from agent.mcp_tools_delta import freeze_window_tools, unavailable_in_window

    monkeypatch.setattr("agent.mcp_tools_delta.freeze_per_compaction_window_enabled", lambda: True)
    monkeypatch.setattr("tools.registry.registry.get_all_tool_names", lambda: ["terminal"])
    agent = SimpleNamespace(
        session_id="sess-bridge",
        tools=[
            _tool_def("terminal"),
            _tool_def("tool_search"),
            _tool_def("tool_describe"),
            _tool_def("tool_call"),
            _tool_def("synthetic_context_tool"),
        ],
        valid_tool_names={"terminal", "tool_search", "tool_describe", "tool_call", "synthetic_context_tool"},
    )
    assert freeze_window_tools(agent) is True
    for name in ("terminal", "tool_search", "tool_describe", "tool_call", "synthetic_context_tool"):
        assert unavailable_in_window(agent, name) is False
