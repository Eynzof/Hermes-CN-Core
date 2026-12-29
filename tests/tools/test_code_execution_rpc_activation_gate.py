"""code_execution_rpc: a direct RPC to a not-yet-activated second-class tool answers with the gate hint.

The execute_code sandbox may not call a deferred tool the session has not activated: the
refusal is the same self-correcting "Call tool_search first" message the main loop emits,
not the generic "not available in execute_code" allow-list error (which would send the
model re-running code instead of activating the tool).
"""

from __future__ import annotations

import json

from tools.code_execution_rpc import _handle_rpc_request


def _call(tool_name: str, *, allowed=frozenset()):
    return _handle_rpc_request(
        {"tool": tool_name, "args": {}},
        allowed_tools=allowed,
        tool_call_counter=[0],
        max_tool_calls=5,
        dispatch=lambda name, args: json.dumps({"ok": True}),
        tool_call_log=[],
        call_start=0.0,
        where="test",
    )


def test_code_execution_rpc_activation_gate_reports_tool_not_activated():
    out = json.loads(_call("web_search"))
    assert out["error"]["code"] == "tool_not_activated"
    assert "Call tool_search first" in out["error"]["message"]
    assert "web_search" in out["error"]["message"]


def test_code_execution_rpc_activation_gate_skips_code_denied_tools():
    # delegate_task is on the execute_code deny list: the allow-list refusal stands
    # (the gate hint would tell the model to activate a tool the sandbox never exposes).
    out = json.loads(_call("delegate_task"))
    assert "error" in out and isinstance(out["error"], str)
    assert "not available in execute_code" in out["error"]


def test_code_execution_rpc_activation_gate_allows_listed_tools():
    out = json.loads(_call("web_search", allowed=frozenset({"web_search"})))
    assert out == {"ok": True}
