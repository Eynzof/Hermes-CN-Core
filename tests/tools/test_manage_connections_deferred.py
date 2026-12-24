"""[CN-fork] P-152: ``manage_connections`` sits behind tool_search by default and stays reachable."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.tool_executor import _unwrap_tool_search_call
from hermes_constants import get_hermes_home
from tools import calls, schemas
from tools.registry import discover_builtin_tools

NAME = "manage_connections"
STATUS_CALL = {"calls": [{"name": NAME, "arguments": {"action": "status", "kind": "mcp"}}]}


@pytest.fixture(autouse=True)
def _builtins():
    discover_builtin_tools()


def _tools(**kwargs) -> dict[str, dict]:
    defs = schemas.get_tool_definitions(enabled_toolsets=["connections", "file"], quiet_mode=True, **kwargs)
    return {d["function"]["name"]: d["function"] for d in defs}


def _agent(**extra) -> SimpleNamespace:
    return SimpleNamespace(enabled_toolsets=["connections", "file"], disabled_toolsets=None, platform="cli", **extra)


def test_default_lists_one_line_that_names_both_jobs():
    tools = _tools()
    assert NAME not in tools
    assert "read_file" in tools
    line = next(row for row in tools["tool_search"]["description"].splitlines() if row.startswith(f"- {NAME}:"))
    assert "app accounts" in line
    assert "install" in line and "MCP servers" in line
    assert not line.endswith("…")


@pytest.mark.parametrize("defer", ["[]", "[session_search]"])
def test_a_user_list_wins_over_the_new_default(defer):
    (get_hermes_home() / "config.yaml").write_text(f"tools:\n  tool_search:\n    defer: {defer}\n", encoding="utf-8")
    assert NAME in _tools()


def test_a_disabled_toolset_is_neither_listed_nor_callable():
    tools = _tools(disabled_toolsets=["connections"])
    assert NAME not in json.dumps(tools)
    out = json.loads(calls.handle_function_call(
        "tool_call", STATUS_CALL, enabled_toolsets=["connections", "file"], disabled_toolsets=["connections"]))
    assert "not available" in out["error"]


def test_describe_and_call_work_and_leave_the_sent_tools_unchanged():
    before = json.dumps(_tools())
    scope = {"enabled_toolsets": ["connections", "file"]}
    described = calls.handle_function_call("tool_describe", {"names": [NAME]}, **scope)
    assert "env_keys" in described
    result = json.loads(calls.handle_function_call("tool_call", STATUS_CALL, **scope))
    assert result["mcp_servers"] == []
    assert json.dumps(_tools()) == before


def test_the_agent_loop_unwraps_it_but_not_for_a_side_agent():
    """The loop needs the real name to open the connection card. A side agent never carries the tool,
    and the bridge must not hand it back."""
    name, args, block = _unwrap_tool_search_call(_agent(), "tool_call", STATUS_CALL)
    assert (name, args["action"], block) == (NAME, "status", None)

    name, _, block = _unwrap_tool_search_call(_agent(side_agent=True), "tool_call", STATUS_CALL)
    assert name == "tool_call"
    assert block and "not available" in block
