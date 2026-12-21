"""Compaction-window tools[] freeze + cumulative MCP delta notice (P-077)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import mcp_tools_delta as delta
from agent import turn_context


def _tool(name, description="v1"):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {}}}}


def _agent(*names):
    return SimpleNamespace(
        tools=[_tool(n) for n in names], valid_tool_names=set(names),
        session_id="s1", log_prefix="",
        _window_tools_frozen=False, _window_tools_snapshot={},
        _mcp_tools_note=None, _mcp_tools_told=None,
    )


@pytest.fixture(autouse=True)
def _freeze_on(monkeypatch):
    monkeypatch.setattr(delta, "freeze_per_compaction_window_enabled", lambda: True)


def test_freeze_captures_snapshot_once():
    agent = _agent("read_file", "terminal")
    assert delta.freeze_window_tools(agent) is True
    assert delta.is_window_frozen(agent) is True
    assert set(agent._window_tools_snapshot) == {"read_file", "terminal"}
    snapshot = dict(agent._window_tools_snapshot)

    agent.tools = [_tool("other")]
    assert delta.freeze_window_tools(agent) is False
    assert agent._window_tools_snapshot == snapshot


def test_freeze_skipped_when_config_disabled(monkeypatch):
    monkeypatch.setattr(delta, "freeze_per_compaction_window_enabled", lambda: False)
    agent = _agent("read_file")
    assert delta.freeze_window_tools(agent) is False
    assert delta.is_window_frozen(agent) is False


def test_delta_note_lists_added_removed_and_changed_and_is_cumulative():
    agent = _agent("read_file", "old_tool", "edited_tool")
    delta.freeze_window_tools(agent)
    before = [dict(t) for t in agent.tools]

    live = [_tool("read_file"), _tool("edited_tool", "v2"), _tool("new_tool")]
    assert delta.stage_tools_index_note(agent, live) is True
    note = agent._mcp_tools_note
    assert "The available tools changed after this compaction window's tools[] was frozen." in note
    assert "new_tool" in note and "old_tool" in note and "edited_tool" in note
    assert "Newly available" in note and "No longer available" in note and "Schema changed" in note
    assert "complete difference" in note
    # No prompt/tools mutation
    assert agent.tools == before
    # Repeat with no new change stages nothing
    assert delta.stage_tools_index_note(agent, live) is False

    # A second change supersedes with the full diff against the frozen snapshot (not incremental)
    live2 = [_tool("read_file"), _tool("edited_tool", "v2"), _tool("new_tool"), _tool("newer_tool")]
    assert delta.stage_tools_index_note(agent, live2) is True
    note2 = agent._mcp_tools_note
    assert "newer_tool" in note2 and "new_tool" in note2 and "old_tool" in note2


def test_delta_note_returns_to_accurate_when_change_undone():
    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    delta.stage_tools_index_note(agent, [_tool("read_file"), _tool("new_tool")])
    agent._mcp_tools_note = None
    assert delta.stage_tools_index_note(agent, [_tool("read_file")]) is True
    assert "accurate again" in agent._mcp_tools_note


def test_unavailable_in_window_requires_frozen_snapshot_and_missing_registry_entry(monkeypatch):
    from tools.registry import registry

    agent = _agent("read_file", "old_tool")
    delta.freeze_window_tools(agent)
    monkeypatch.setattr(registry, "get_all_tool_names", lambda: ["read_file", "terminal"])
    assert delta.unavailable_in_window(agent, "old_tool") is True
    assert delta.unavailable_in_window(agent, "read_file") is False
    assert delta.unavailable_in_window(agent, "never_seen") is False

    monkeypatch.setattr(registry, "get_all_tool_names", lambda: ["read_file", "old_tool"])
    assert delta.unavailable_in_window(agent, "old_tool") is False


def test_consume_mcp_note_is_one_shot():
    agent = SimpleNamespace(_mcp_tools_note="[System: note]")
    assert turn_context.consume_mcp_tools_note(agent) == "[System: note]"
    assert turn_context.consume_mcp_tools_note(agent) == ""


def test_merge_gateway_notes_includes_mcp_note_once(monkeypatch):
    monkeypatch.setattr(turn_context, "forward_lsp_verdicts", lambda agent: None)
    monkeypatch.setattr(turn_context, "pop_plugin_notices", lambda agent: "")
    agent = SimpleNamespace(_mcp_tools_note="[System: tools changed]")
    messages = [{"role": "user", "content": "hi"}]
    merged = turn_context._merge_gateway_notes(agent, messages, 0, "")
    assert merged == "[System: tools changed]"
    assert turn_context._merge_gateway_notes(agent, messages, 0, "") == ""


def test_unfreeze_clears_window_state():
    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    delta.stage_tools_index_note(agent, [_tool("read_file"), _tool("new")])
    delta.unfreeze_window_tools(agent)
    assert agent._window_tools_frozen is False
    assert agent._window_tools_snapshot == {}
    assert agent._mcp_tools_note is None
    assert agent._mcp_tools_told is None
