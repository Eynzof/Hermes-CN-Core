"""PTC v2: dynamic compact typed execute_code stubs + structured error values."""

from __future__ import annotations

import json

from tools.code_execution_tool import (
    generate_hermes_tools_module,
    is_code_denied,
)
from tools.code_execution_rpc import _handle_rpc_request


def _td(name, description, props=None, required=None):
    params = {"type": "object", "properties": props or {}}
    if required:
        params["required"] = required
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": params}}


def test_dynamic_stubs_use_live_defs_and_one_line_docs():
    defs = [
        _td("read_file", "Read a file with lines and pagination. Extra prose follows here.",
            {"path": {"type": "string"}, "offset": {"type": "integer", "default": 1},
             "limit": {"type": "integer"}}, ["path"]),
        _td("mcp_extra", "Extra activated capability that does a thing.",
            {"q": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}}, ["q"]),
        _td("mcp_other", "Not activated yet.",
            {"x": {"type": "string"}}, ["x"]),
        _td("memory", "Denied tool must not be stubbed.", {}, []),
    ]
    cfg = {"dynamic_stubs": True, "deny_tools": ["memory", "browser_*"]}
    src = generate_hermes_tools_module(
        ["read_file"], tool_defs=defs, activated=frozenset({"mcp_extra", "memory"}),
        config=cfg,
    )
    assert "def read_file(path: str, offset: int = 1, limit: int = None):" in src
    assert '"""Read a file with lines and pagination."""' in src
    assert "def mcp_extra(q: str, tags: list[str] = None):" in src
    assert "def mcp_other(" not in src
    assert "def memory(" not in src
    assert "def mcp_extra(" in src


def test_dynamic_stubs_disabled_restores_legacy_static():
    src = generate_hermes_tools_module(
        ["read_file"], tool_defs=[_td("read_file", "x", {"path": {"type": "string"}}, ["path"])],
        activated=frozenset({"mcp_extra"}), config={"dynamic_stubs": False},
    )
    assert "def read_file(" in src
    assert "def mcp_extra(" not in src


def test_rpc_deferred_tool_returns_structured_tool_not_activated(monkeypatch):
    import tools.tool_search as ts
    monkeypatch.setattr(ts, "is_deferrable_tool_name", lambda name, cfg=None: name == "mcp_deferred")
    calls = []
    result = _handle_rpc_request(
        {"tool": "mcp_deferred", "args": {"q": "hi"}},
        allowed_tools=frozenset({"read_file"}),
        tool_call_counter=[0], max_tool_calls=5,
        dispatch=lambda name, args: calls.append((name, args)) or "{}",
        tool_call_log=[], call_start=0.0, where="test",
    )
    body = json.loads(result)
    assert body["error"]["code"] == "tool_not_activated"
    assert "Call tool_search first" in body["error"]["message"]
    assert calls == []


def test_rpc_activated_tool_dispatches_and_counts_budget():
    counter = [0]
    log = []
    result = _handle_rpc_request(
        {"tool": "mcp_extra", "args": {"q": "hi"}},
        allowed_tools=frozenset({"read_file", "mcp_extra"}),
        tool_call_counter=counter, max_tool_calls=5,
        dispatch=lambda name, args: json.dumps({"ok": True, "name": name}),
        tool_call_log=log, call_start=0.0, where="test",
    )
    assert json.loads(result)["name"] == "mcp_extra"
    assert counter == [1] and log[0]["tool"] == "mcp_extra"


def test_code_deny_patterns():
    assert is_code_denied("browser_exec", {"deny_tools": ["browser_*"]})
    assert is_code_denied("memory", {"deny_tools": ["memory"]})
    assert not is_code_denied("read_file", {"deny_tools": ["memory"]})
