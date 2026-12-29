"""turn_tool_validation: eager-mode mid-window tool additions and hidden tools.

An eager-mode delta note lists tools added after the frozen ``tools[]``; those names are
directly callable by the next request. A hidden tool is refused with its own non-strike
message instead of the unknown-name error.
"""

from __future__ import annotations

from types import SimpleNamespace

from tools.registry import registry


def test_turn_tool_validation_hidden_window_tool_is_blocked_with_its_own_message():
    from agent.turn_tool_validation import _blocked_call_message, _hidden_window_tool

    agent = SimpleNamespace(_window_hidden_tools=frozenset({"cronjob_manage"}), valid_tool_names=set())
    assert _hidden_window_tool(agent, "cronjob_manage") == "cronjob_manage"
    assert _hidden_window_tool(agent, "read_file") == ""
    message = _blocked_call_message(agent, "cronjob_manage")
    assert message == "Tool 'cronjob_manage' is hidden in this session. Use the remaining tools."


def test_turn_tool_validation_accepted_window_added_intersects_scoped_live_registry(monkeypatch):
    from agent import turn_tool_validation as ttv

    agent = SimpleNamespace(
        _window_added_tools=frozenset({"mcp_late_tool", "mcp_removed_tool"}),
        enabled_toolsets=["mcp-sp"], disabled_toolsets=[],
    )
    defs = [{"type": "function", "function": {"name": "mcp_late_tool", "parameters": {}}}]
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda **kw: defs)
    monkeypatch.setattr(registry, "get_all_tool_names", lambda: ["mcp_late_tool"])
    monkeypatch.setattr("tools.tool_search.hidden_tool_names", lambda: frozenset())
    # mcp_removed_tool is no longer in the live registry → not accepted.
    assert ttv._accepted_window_added(agent) == {"mcp_late_tool"}


def test_turn_tool_validation_accepted_window_added_empty_without_note(monkeypatch):
    from agent import turn_tool_validation as ttv

    assert ttv._accepted_window_added(SimpleNamespace(_window_added_tools=frozenset())) == set()
    assert ttv._accepted_window_added(SimpleNamespace()) == set()
