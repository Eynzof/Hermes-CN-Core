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
    assert agent._window_added_tools == frozenset()
    assert agent._window_hidden_tools == frozenset()


def _tool_full(name, description="v1", props=None, required=None):
    td = _tool(name, description)
    params = {"type": "object", "properties": props or {}}
    if required:
        params["required"] = required
    td["function"]["parameters"] = params
    return td


def test_eager_midwindow_note_carries_signatures_without_bridge_names():
    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    assert agent._window_bridge_active is False
    added = _tool_full("mcp_sp_late", "Late capability.", {"q": {"type": "string"}}, ["q"])
    assert delta.stage_tools_index_note(agent, [_tool("read_file"), added]) is True
    note = agent._mcp_tools_note
    assert "Newly available — call directly by name:" in note
    assert "mcp_sp_late(q: str)" in note
    assert "tool_search" not in note and "tool_call" not in note and "tool_describe" not in note
    assert agent._window_added_tools == frozenset({"mcp_sp_late"})


def test_eager_note_overflow_lists_names_and_reload_hint():
    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    live = [_tool("read_file")]
    for i in range(120):
        live.append(_tool_full(f"ext_tool_{i:03d}", "capability " + ("word " * 40),
                               {"arg_one": {"type": "string"}}, ["arg_one"]))
    assert delta.stage_tools_index_note(agent, live) is True
    note = agent._mcp_tools_note
    assert "ask the user to reload tools" in note
    assert len(note) < 20_000


def test_bridge_mode_note_keeps_bridge_wording():
    agent = _agent("read_file", "tool_search", "tool_call", "tool_describe")
    delta.freeze_window_tools(agent)
    assert agent._window_bridge_active is True
    assert delta.stage_tools_index_note(agent, [_tool("read_file"), _tool("new_tool")]) is True
    note = agent._mcp_tools_note
    assert "search for them with tool_search" in note and "tool_call" in note
    assert agent._window_added_tools == frozenset()


def _validation_agent(valid_names, *, added=frozenset(), hidden=frozenset()):
    from run_agent import AIAgent
    agent = AIAgent.__new__(AIAgent)
    agent.provider, agent.model, agent.session_id = "nous", "m", "s1"
    agent.tools = [_tool(n) for n in valid_names]
    agent.valid_tool_names = set(valid_names)
    agent.log_prefix, agent._base_url, agent.api_mode = "", "https://api.example.invalid/v1", "chat_completions"
    agent._invalid_tool_retries = agent._invalid_json_retries = 0
    agent.enabled_toolsets, agent.disabled_toolsets = ["terminal"], None
    agent._vprint = lambda *a, **k: None
    agent._window_added_tools = frozenset(added)
    agent._window_hidden_tools = frozenset(hidden)
    return agent


def test_eager_note_listed_tool_call_is_accepted(monkeypatch):
    import json
    from agent.turn_tool_validation import validate_tool_calls
    from types import SimpleNamespace
    import tools.tool_search as ts

    monkeypatch.setattr(ts, "is_hidden_tool_name", lambda *_a, **_k: False)
    agent = _validation_agent({"terminal", "read_file"}, added={"mcp_sp_late"})
    monkeypatch.setattr("agent.turn_tool_validation._accepted_window_added", lambda _a: {"mcp_sp_late"})
    tc = SimpleNamespace(id="call_1", type="function",
                         function=SimpleNamespace(name="mcp_sp_late", arguments='{"q": "hi"}'))
    message = SimpleNamespace(content="", tool_calls=[tc], provider_data=None)
    verdict = validate_tool_calls(agent, message, "tool_calls", messages=[], conversation_history=[],
                                  api_call_count=1, effective_task_id="t1")
    assert verdict.action == "ok" and tc.function.name == "mcp_sp_late"


def test_hidden_tool_call_is_non_strike_blocked():
    from agent.turn_tool_validation import validate_tool_calls
    from types import SimpleNamespace

    agent = _validation_agent({"terminal", "read_file"}, hidden={"secret_tool"})
    tc = SimpleNamespace(id="call_1", type="function",
                         function=SimpleNamespace(name="secret_tool", arguments="{}"))
    message = SimpleNamespace(content="", tool_calls=[tc], provider_data=None)
    messages = []
    verdict = validate_tool_calls(agent, message, "tool_calls", messages=messages, conversation_history=[],
                                  api_call_count=1, effective_task_id="t1")
    assert verdict.action == "continue"
    assert verdict.blocked_results
    assert "hidden in this session" in next(iter(verdict.blocked_results.values()))
    assert agent._invalid_tool_retries == 0
