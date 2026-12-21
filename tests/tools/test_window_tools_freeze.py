"""Compaction-window tools[] freeze behavior (P-077)."""
from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace

import pytest

from agent import mcp_tools_delta as delta
from tools import mcp_tool_agent as _mcp_agent


def _tool(name, description="v1"):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {}}}}


def _agent(*names):
    a = SimpleNamespace()
    a.tools = [_tool(n) for n in names]
    a.valid_tool_names = set(names)
    a.enabled_toolsets = None
    a.disabled_toolsets = None
    a.session_id = None
    a.platform = None
    a._window_tools_frozen = False
    a._window_tools_snapshot = {}
    a._mcp_tools_note = None
    a._mcp_tools_told = None
    return a


@pytest.fixture(autouse=True)
def _freeze_config(monkeypatch):
    monkeypatch.setattr(delta, "freeze_per_compaction_window_enabled", lambda: True)


def _serve(monkeypatch, defs, registered):
    import model_tools
    from tools.registry import registry
    monkeypatch.setattr(model_tools, "get_tool_definitions", lambda **kw: list(defs))
    monkeypatch.setattr(registry, "get_all_tool_names", lambda: list(registered))


def test_frozen_window_keeps_tools_byte_identical_across_add_remove_and_edit(monkeypatch):
    agent = _agent("read_file", "terminal")
    delta.freeze_window_tools(agent)
    before = json.dumps(agent.tools, sort_keys=True)
    before_objs = list(agent.tools)

    # Added tool + removed tool + schema edit in one registry change.
    fresh = [_tool("read_file", "v2"), _tool("new_tool")]
    _serve(monkeypatch, fresh, ["read_file", "new_tool"])
    added = _mcp_agent.refresh_agent_mcp_tools(agent, preserve_prefix=True)

    assert added == set()
    assert agent.tools == before_objs
    assert json.dumps(agent.tools, sort_keys=True) == before
    assert set(agent.valid_tool_names) == {"read_file", "terminal"}
    assert agent._mcp_tools_note and "new_tool" in agent._mcp_tools_note
    assert "terminal" in agent._mcp_tools_note and "read_file" in agent._mcp_tools_note


def test_freeze_per_compaction_window_false_restores_prefix_merge(monkeypatch):
    agent = _agent("read_file", "terminal")
    delta.freeze_window_tools(agent)
    monkeypatch.setattr(delta, "freeze_per_compaction_window_enabled", lambda: False)
    agent.tools[0]["function"]["description"] = "already sent bytes"
    sent = json.dumps(agent.tools[0], sort_keys=True)

    fresh = [_tool("read_file", "v2"), _tool("new_tool")]
    _serve(monkeypatch, fresh, ["read_file", "new_tool"])
    added = _mcp_agent.refresh_agent_mcp_tools(agent, preserve_prefix=True)

    assert added == {"new_tool"}
    assert json.dumps(agent.tools[0], sort_keys=True) == sent  # existing bytes preserved
    assert [t["function"]["name"] for t in agent.tools] == ["read_file", "new_tool"]  # terminal dropped
    assert agent._mcp_tools_note is None


def test_compaction_refresh_unfreezes_and_publishes_fresh_array(monkeypatch):
    from agent.conversation_compression import _refresh_agent_tool_definitions

    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    _serve(monkeypatch, [_tool("read_file"), _tool("new_tool")], ["read_file", "new_tool"])

    _refresh_agent_tool_definitions(agent)

    assert delta.is_window_frozen(agent) is False
    assert "new_tool" in agent.valid_tool_names
    assert "new_tool" in [t["function"]["name"] for t in agent.tools]


def test_explicit_reload_unfreezes_window(monkeypatch):
    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    _serve(monkeypatch, [_tool("read_file", "v2")], ["read_file"])

    _mcp_agent.refresh_agent_mcp_tools(agent)

    assert delta.is_window_frozen(agent) is False
    assert agent.tools[0]["function"]["description"] == "v2"


def test_between_turns_refresh_triggers_note_for_newly_registered_tool(monkeypatch):
    from agent import turn_context

    agent = _agent("read_file")
    delta.freeze_window_tools(agent)
    _serve(monkeypatch, [_tool("read_file"), _tool("new_tool")], ["read_file", "new_tool"])
    sys.modules.setdefault("tools.mcp_tool", types.ModuleType("tools.mcp_tool"))
    monkeypatch.setattr("tools.mcp_tool_discovery.has_registered_mcp_tools", lambda: True)

    turn_context._refresh_mcp_tools_between_turns(agent)

    assert [t["function"]["name"] for t in agent.tools] == ["read_file"]
    assert agent._mcp_tools_note and "new_tool" in agent._mcp_tools_note


def test_removed_tool_direct_call_is_a_non_strike_unavailable_error(monkeypatch):
    from agent.turn_tool_validation import validate_tool_calls
    from run_agent import AIAgent
    from tools.registry import registry

    agent = AIAgent.__new__(AIAgent)
    agent.provider, agent.model, agent.session_id, agent.tools = "nous", "m", "s1", []
    agent.valid_tool_names = {"terminal"}
    agent.log_prefix, agent._base_url, agent.api_mode = "", "https://api.example.invalid/v1", "chat_completions"
    agent._invalid_tool_retries = agent._invalid_json_retries = 0
    agent.enabled_toolsets, agent.disabled_toolsets = None, None
    agent._vprint = lambda *a, **k: None
    agent._window_tools_frozen = True
    agent._window_tools_snapshot = {"gone_tool": "abcdef123456", "terminal": "111111111111"}
    monkeypatch.setattr(registry, "get_all_tool_names", lambda: ["terminal"])

    tc = SimpleNamespace(id="call_1", type="function",
                         function=SimpleNamespace(name="gone_tool", arguments="{}"))
    messages = []
    message = SimpleNamespace(content="", tool_calls=[tc], provider_data=None)
    verdict = validate_tool_calls(agent, message, "tool_calls", messages=messages,
                                  conversation_history=[], api_call_count=1, effective_task_id="t1")

    assert verdict.action == "continue"
    assert agent._invalid_tool_retries == 0
    errors = [m["content"] for m in messages if m.get("role") == "tool"]
    assert errors and "currently unavailable" in errors[0]
    assert "gone_tool" in errors[0]


def test_new_tool_after_freeze_is_found_by_tool_search_and_callable(monkeypatch):
    from tools.registry import registry
    from tools.tool_search import dispatch_tool_search
    from agent.tool_search_activation import reset_session_activation
    import model_tools

    name = "demo_extra_after_freeze"
    schema = {"name": name, "description": "Demo extra tool registered mid-window.",
              "parameters": {"type": "object", "properties": {}}}
    registry.register(name=name, handler=lambda args, **kw: json.dumps({"ran": True}),
                      schema=schema, toolset="mcp-demo")
    try:
        reset_session_activation("sess-freeze")
        live_defs = [_tool("read_file"), {"type": "function", "function": schema}]
        found = json.loads(dispatch_tool_search(
            {"exact_name": name}, current_tool_defs=live_defs, session_key="sess-freeze"))
        assert name in found["tools"]
        assert name in found["activated"]

        result = model_tools.handle_function_call(
            "tool_call", {"calls": [{"name": name, "arguments": {}}]},
            session_id="sess-freeze", enabled_toolsets=None)
        assert "ran" in str(result)
    finally:
        registry.deregister(name)
        reset_session_activation("sess-freeze")
