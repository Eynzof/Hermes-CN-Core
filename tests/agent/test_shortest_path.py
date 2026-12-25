"""Deterministic shortest-path scenarios over the real agent loop and FakeLLMServer.

Each test drives ``AIAgent.run_conversation`` through a scripted policy that performs
exactly the actions an omniscient model would take, then asserts the harness budget
(requests, mistakes, tool-result/surface token peaks, prefix stability). No live model,
no network, no sleeps.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any

from tests.fakes.fake_llm_provider import Text, ToolCall
from tests.fakes.shortest_path import (
    Budget,
    Scenario,
    ShortestPath,
    all_tool_events,
    last_tool_result,
    run_scenario,
)

# Deterministic tool-surface configs for scenarios.
# Eager: connectors off removes manage_connections (which would force the bridge),
# and the tool_search auto legs are disabled so every enabled tool stays visible.
# (Spaces in YAML are escaped so the indentation cannot be lost in source formatting.)
_NL = chr(10)
_S2 = chr(32) * 2
_S4 = chr(32) * 4
_EAGER_TOOLS_CONFIG = _NL.join([
    "tools:",
    _S2 + "connectors:",
    _S4 + "enabled: false",
    _S2 + "tool_search:",
    _S4 + "enabled: auto",
    _S4 + "surface_budget_tokens: 0",
    _S4 + "defer_max_tools: 0",
    _S4 + "defer_max_tokens: 200000",
    _S4 + "auto_context_ratio: 1.0",
]) + _NL
_BRIDGE_ON_CONFIG = _NL.join([
    "tools:",
    _S2 + "tool_search:",
    _S4 + "enabled: on",
]) + _NL


def _tool_results(body: dict[str, Any]) -> list[str]:
    return [
        m.get("content") if isinstance(m.get("content"), str) else str(m.get("content") or "")
        for m in (body.get("messages") or [])
        if isinstance(m, dict) and m.get("role") == "tool"
    ]


def _sp01_setup(ws: Path, home: Path) -> None:
    (ws / "a.txt").write_text("foo\nsecond line\n", encoding="utf-8")


def test_sp01_read_patch_done(tmp_path):
    def step_read(body):
        if not _tool_results(body):
            return ToolCall("read_file", {"path": "a.txt"})
        return None

    def step_patch(body):
        if len(_tool_results(body)) == 1:
            return ToolCall("patch", {"path": "a.txt", "old_string": "foo", "new_string": "bar"})
        return None

    def verify(res):
        content = (tmp_path / "ws" / "a.txt").read_text(encoding="utf-8")
        assert content.startswith("bar\n"), f"patch did not apply: {content!r}"
        assert res.final_response == "done"

    scenario = Scenario(
        name="sp01",
        policy=ShortestPath(step_read, step_patch),
        budget=Budget(
            max_main_requests=3,
            max_tool_calls=2,
            max_tool_result_tokens_peak=500,
        ),
        setup=_sp01_setup,
        verify=verify,
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 3
    assert result.metrics["invalid_tool_calls"] == 0
    assert result.metrics["gate_refusals"] == 0
    assert result.metrics["repeated_calls"] == 0


def _sp02_setup(ws: Path, home: Path) -> None:
    lines = [f"line {i:03d} filler" for i in range(1, 301)]
    lines[149] = "line 150 has the needle here"
    (ws / "big.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_sp02_search_read_done(tmp_path):
    def step_search(body):
        if not _tool_results(body):
            return ToolCall("search_files", {"pattern": "needle", "path": "."})
        return None

    def step_read(body):
        results = _tool_results(body)
        if len(results) != 1:
            return None
        match = re.search(r"(?:big\.txt|line)\D{0,4}(\d+)", results[0])
        line_no = int(match.group(1)) if match else 150
        line_no = max(1, min(300, line_no))
        return ToolCall("read_file", {"path": "big.txt", "offset": line_no, "limit": 20})

    scenario = Scenario(
        name="sp02",
        policy=ShortestPath(step_search, step_read),
        budget=Budget(max_main_requests=3, max_tool_calls=2),
        setup=_sp02_setup,
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 3
    assert result.metrics["mistakes_total"] == 0
    assert result.metrics["prefix_breaks"] == []


def test_sp11_rtk_default_off_and_config_opt_in(tmp_path, monkeypatch):
    from tools.rtk_provision import _rtk_available
    from tools.terminal_tool_config import _reset_token_kill_cache
    marker = tmp_path / "rtk-called.marker"
    calls: list[tuple[str, bool]] = []

    def fake_available():
        return True

    def fake_rewrite(command, token_kill, exclude_read=False):
        calls.append((command, bool(token_kill)))
        if token_kill:
            marker.write_text("called", encoding="utf-8")
        return command, False

    _rtk_available.cache_clear()
    _reset_token_kill_cache()
    monkeypatch.setattr("tools.rtk_provision._rtk_available", fake_available)
    monkeypatch.setattr("tools.terminal_command_rewrite._maybe_rewrite_shell_command_with_rtk", fake_rewrite)

    def terminal_step(body):
        if not _tool_results(body):
            return ToolCall("terminal", {"command": "git status", "timeout": 30})
        return None

    default_scenario = Scenario(
        name="sp11-default",
        policy=ShortestPath(terminal_step),
        budget=Budget(max_main_requests=2, max_tool_calls=1),
    )
    default_result = run_scenario(default_scenario, tmp_path / "default")
    assert default_result.metrics["main_requests"] == 2
    assert calls == []
    assert not marker.exists()

    _reset_token_kill_cache()
    enabled_scenario = Scenario(
        name="sp11-enabled",
        policy=ShortestPath(terminal_step),
        budget=Budget(max_main_requests=2, max_tool_calls=1),
        config_extra="terminal:\n  token_kill: true\n",
    )
    enabled_result = run_scenario(enabled_scenario, tmp_path / "enabled")
    assert enabled_result.metrics["main_requests"] == 2
    assert calls == [("git status", True)]
    assert marker.exists()


def _fake_mcp_schema(name: str, description: str, *, param: bool = False) -> dict:
    props = {"q": {"type": "string", "description": "query text"}} if param else {}
    params = {"type": "object", "properties": props}
    if param:
        params["required"] = ["q"]
    return {"name": name, "description": description, "parameters": params}


def _register_fake_mcp(name: str, *, description: str, toolset: str = "mcp-sp",
                       param: bool = False, result: dict | None = None) -> None:
    from tools.registry import registry

    def _handler(args, **kw):
        payload = result if result is not None else {"ok": True, "tool": name}
        return json.dumps(payload)

    registry.register(
        name=name, toolset=toolset, schema=_fake_mcp_schema(name, description, param=param),
        handler=_handler,
    )


def _called_names(body: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for msg in body.get("messages") or []:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict) and fn.get("name"):
                    names.append(str(fn["name"]))
    return names


def _deregister(names: list[str]) -> None:
    from tools.registry import registry
    for name in names:
        try:
            registry.deregister(name)
        except Exception:
            pass


def test_sp04_surface_budget_defers_large_fake_mcp_surface(tmp_path):
    target = "mcp_sp_target"
    names = [f"mcp_sp_tool_{i:02d}" for i in range(80)] + [target]
    filler = ("filler capability description " * 12).strip()
    try:
        for name in names:
            desc = f"Target capability {target} lookup helper." if name == target else filler
            _register_fake_mcp(name, description=desc, param=(name == target))
        def policy(body):
            called = _called_names(body)
            if "tool_search" not in called:
                return ToolCall("tool_search", {"exact_name": target})
            if "tool_call" not in called:
                return ToolCall("tool_call", {"calls": [{"name": target, "arguments": {"q": "hello"}}]})
            return Text("done")

        scenario = Scenario(
            name="sp04",
            policy=policy,
            budget=Budget(
                max_main_requests=3, max_tool_calls=2,
                max_gate_refusals=0, max_surface_tokens=14000,
            ),
            extra_toolsets=("mcp-sp",),
        )
        result = run_scenario(scenario, tmp_path)
        assert result.metrics["main_requests"] == 3
        assert result.metrics["surface_tokens_peak"] <= 14000
        assert result.metrics["gate_refusals"] == 0
        assert result.metrics["invalid_tool_calls"] == 0
        calls, results = all_tool_events(result.main)
        assert any(calls[tid][0] == "tool_call" and '"ok": true' in r for tid, r in results.items() if tid in calls)
    finally:
        _deregister(names)


def test_sp10_listing_budget_and_single_search(tmp_path):
    target = "mcp_sp10__target_tool"
    names = [f"mcp_sp10__filler_{i:03d}" for i in range(119)] + [target]
    try:
        for name in names:
            desc = ("target capability unique lookup helper " if name == target else "filler capability ") + ("z" * 4500)
            _register_fake_mcp(name, description=desc, toolset="mcp-sp10")
        scenario = Scenario(
            name="sp10",
            policy=lambda body: (
                ToolCall("tool_search", {"queries": ["unique target"]})
                if "tool_search" not in _called_names(body)
                else ToolCall("tool_call", {"calls": [{"name": target, "arguments": {}}]})
                if "tool_call" not in _called_names(body)
                else Text("done")
            ),
            budget=Budget(
                max_main_requests=3, max_tool_calls=2, max_gate_refusals=0,
                # 6000 → 6300: execute_code / delegate_task / skill_view are first-class again
                # (the prompt names them outright), which costs ~1.7k tokens over a 9-tool surface.
                max_surface_tokens=6300,
            ),
            extra_toolsets=("mcp-sp10",),
 config_extra=_BRIDGE_ON_CONFIG + _S4 + "listing_max_tokens: 400" + _NL,
        )
        result = run_scenario(scenario, tmp_path)
        calls, _results = all_tool_events(result.main)
        assert sum(1 for name, _ in calls.values() if name == "tool_search") == 1
        assert result.metrics["surface_tokens_peak"] <= 6300
        assert result.metrics["gate_refusals"] == 0
    finally:
        _deregister(names)


def _sp05_setup(ws: Path, home: Path) -> None:
    (ws / "note.txt").write_text("sp05\n", encoding="utf-8")


def test_sp05a_eager_midwindow_add_is_directly_callable(tmp_path):
    late = "mcp_sp_late"
    added_captured: dict[str, object] = {}

    def between(agent, home, turn_idx):
        if turn_idx != 0:
            return
        _register_fake_mcp(late, description="Late-binding MCP capability.", param=True,
                           result={"ok": True, "value": "late-ok"})
        from tools.mcp_tool_agent import refresh_agent_mcp_tools
        added_captured["added"] = refresh_agent_mcp_tools(agent, preserve_prefix=True)

    def policy(body):
        is_turn2 = any(
            isinstance(m, dict) and m.get("role") == "user" and "turn two" in str(m.get("content") or "")
            for m in body.get("messages") or []
        )
        if not is_turn2:
            return Text("first done")
        if "mcp_sp_late" not in _called_names(body):
            return ToolCall("mcp_sp_late", {"q": "hi"})
        return Text("done")

    def verify(res):
        calls, results = all_tool_events(res.main)
        assert any(name == "mcp_sp_late" and "late-ok" in results.get(tid, "")
                   for tid, (name, _args) in calls.items())
        turn2 = res.main[1]
        note_text = ""
        for msg in turn2.get("messages") or []:
            content = str(msg.get("content") or "")
            if "The available tools changed" in content:
                note_text = content
        assert "mcp_sp_late" in note_text
        assert "mcp_sp_late(q: str)" in note_text
        assert "tool_search" not in note_text and "tool_call" not in note_text and "tool_describe" not in note_text
        assert res.metrics["prefix_breaks"] == []
        assert res.metrics["mistakes_total"] == 0

    try:
        scenario = Scenario(
            name="sp05a", policy=policy, budget=Budget(max_main_requests=3, max_tool_calls=1),
            turns=("turn one", "turn two"), setup=_sp05_setup, between_turns=between, verify=verify,
            extra_toolsets=("mcp-sp",),
 config_extra=_EAGER_TOOLS_CONFIG,
        )
        result = run_scenario(scenario, tmp_path)
        assert result.metrics["main_requests"] == 3
        assert added_captured["added"] == set()
    finally:
        _deregister([late])


def test_sp05b_bridged_midwindow_add_needs_search(tmp_path):
    late = "mcp_sp_late_b"

    def between(agent, home, turn_idx):
        if turn_idx == 0:
            _register_fake_mcp(late, description="Late-binding bridged capability.", param=True,
                               result={"ok": True, "value": "late-ok-b"})
            from tools.mcp_tool_agent import refresh_agent_mcp_tools
            refresh_agent_mcp_tools(agent, preserve_prefix=True)

    def policy(body):
        is_turn2 = any(
            isinstance(m, dict) and m.get("role") == "user" and "turn two" in str(m.get("content") or "")
            for m in body.get("messages") or []
        )
        if not is_turn2:
            return Text("first done")
        called = _called_names(body)
        if "tool_search" not in called:
            return ToolCall("tool_search", {"exact_name": late})
        if "tool_call" not in called:
            return ToolCall("tool_call", {"calls": [{"name": late, "arguments": {"q": "hi"}}]})
        return Text("done")

    def verify(res):
        calls, results = all_tool_events(res.main)
        assert any(name == "tool_call" and "late-ok-b" in results.get(tid, "")
                   for tid, (name, _args) in calls.items())
        turn2 = res.main[1]
        note_text = ""
        for msg in turn2.get("messages") or []:
            content = str(msg.get("content") or "")
            if "The available tools changed" in content:
                note_text = content
        assert "tool_search" in note_text and "tool_call" in note_text
        assert res.metrics["prefix_breaks"] == []
        assert res.metrics["gate_refusals"] == 0

    try:
        scenario = Scenario(
            name="sp05b", policy=policy, budget=Budget(max_main_requests=4, max_tool_calls=2, max_gate_refusals=0),
            turns=("turn one", "turn two"), setup=_sp05_setup, between_turns=between, verify=verify,
            extra_toolsets=("mcp-sp",),
 config_extra=_BRIDGE_ON_CONFIG,
        )
        result = run_scenario(scenario, tmp_path)
        assert result.metrics["main_requests"] == 4
    finally:
        _deregister([late])


def _sp09_setup(ws: Path, home: Path) -> None:
    for i in range(10):
        (ws / f"file_{i}.txt").write_text(f"line one of file {i}\nline two\n", encoding="utf-8")


def test_sp09_execute_code_batches_ten_reads_in_one_round_trip(tmp_path):
    script = (
        "from hermes_tools import read_file\n"
        "results = [read_file(path=f'file_{i}.txt', offset=1, limit=20) for i in range(10)]\n"
        "print('SUMMARY:' + ','.join(str(r.get('total_lines')) for r in results))\n"
    )

    def policy(body):
        if "execute_code" not in _called_names(body):
            return ToolCall("execute_code", {"code": script})
        return Text("done")

    def verify(res):
        calls, results = all_tool_events(res.main)
        out = json.loads(next(r for tid, r in results.items() if calls[tid][0] == "execute_code"))
        assert out.get("status") == "success", out
        assert "SUMMARY:2,2,2,2,2,2,2,2,2,2" in out.get("output", ""), out
        assert out.get("tool_calls_made") == 10 or out.get("tool_calls") == 10
        assert res.metrics["mistakes_total"] == 0

    scenario = Scenario(
        name="sp09", policy=policy,
        budget=Budget(
            max_main_requests=2, max_tool_calls=1, max_invalid_tool_calls=0,
            max_tool_result_tokens_peak=1200,
        ),
        setup=_sp09_setup, verify=verify,
        config_extra="platform_toolsets:\n  cli: [file, code_execution]\n",
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 2


def test_sp06_compaction_preserves_planted_fact_and_answer(tmp_path):
    fact = "PLANTED-FACT-7231"
    sentinel = "ORIGINAL-BIG-SENTINEL"
    # The sentinel sits at the far end so the compressor's deterministic quote of the
    # compacted user message (a short prefix) does not carry it into the summary;
    # only the aux summariser's planted fact survives compaction.
    # The padding is ~1,600 tokens past the threshold: the trigger is a token count and the
    # host's own environment block (a Windows shell paragraph, longer temp paths) moves the
    # prompt by a few hundred tokens, so the scenario must not sit on the line.
    big = f"{fact} " + ("padding " * 4000) + sentinel
    filler = "filler words here " * 120
    turns = (big, filler, "filler turn three", "please recall the planted fact")

    def policy(body):
        return Text("ack")

    aux_seen: list[dict] = []

    def aux(body):
        from tests.fakes.fake_llm_provider import is_compression_request
        if is_compression_request(body):
            aux_seen.append(body)
            return Text(f"## Goal\nThe planted fact is {fact}.\n## Progress\n### Done\n- recorded {fact}\n")
        return Text("aux ok")

    def dynamic_policy(body):
        blob = json.dumps(body)
        if fact in blob and sentinel not in blob:
            return Text(fact)
        return policy(body)

    # The final turn's request runs after compaction; detect it by the absence of the
    # original big sentinel and answer only when the planted fact survived in the summary.
    def verify(res):
        assert res.final_response == fact, res.final_response
        assert res.metrics["compaction_requests"] == 1, res.metrics
        assert res.metrics["prefix_break_count"] == 1, res.metrics["prefix_breaks"]
        assert fact in json.dumps(res.main[-1])
        assert sentinel not in json.dumps(res.main[-1])

    scenario = Scenario(
        name="sp06", policy=dynamic_policy, aux=aux,
        budget=Budget(
            max_main_requests=4, allowed_compactions=1, max_compaction_requests=1,
        ),
        turns=turns, verify=verify,
        context_length=64000,
        config_extra=(
            "platform_toolsets:\n  cli: [clarify]\n"
            "compression:\n  prepare_ahead: true\n  threshold_tokens: 8200\n"
            "  protect_first_n: 0\n  protect_last_n: 2\n"
 "auxiliary:" + _NL + _S2 + "title_generation:" + _NL + _S4 + "enabled: false" + _NL
        ),
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 4
    assert result.metrics["compaction_requests"] == 1
    assert result.metrics["prefix_break_count"] == 1


def test_sp12_auto_prepare_ahead_skips_short_session(tmp_path):
    turns = ("short request",)

    def policy(body):
        return Text("done")

    scenario = Scenario(
        name="sp12a", policy=policy, budget=Budget(max_main_requests=1),
        turns=turns, context_length=64000,
        config_extra=(
            "platform_toolsets:\n  cli: [clarify]\n"
            "compression:\n  prepare_ahead: auto\n  protect_last_n: 2\n"
 "auxiliary:" + _NL + _S2 + "title_generation:" + _NL + _S4 + "enabled: false" + _NL
        ),
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 1
    assert result.metrics["compaction_requests"] == 0


def test_sp12_auto_prepare_ahead_compacts_once_past_hard_line(tmp_path):
    # ~2,700 tokens past the cap, so the host's own environment block (~300 tokens: the Windows
    # shell paragraph and longer temp paths) cannot move the scenario off the hard line.
    big = "x" * 52000

    def policy(body):
        blob = json.dumps(body)
        if "please finish" in blob:
            return Text("done")
        return Text("ack")

    def aux(body):
        from tests.fakes.fake_llm_provider import is_compression_request
        if is_compression_request(body):
            return Text("## Goal\nKeep the task state.\n## Progress\n### Done\n- summarized\n")
        return Text("aux ok")

    scenario = Scenario(
        name="sp12b", policy=policy, aux=aux,
        budget=Budget(max_main_requests=4, allowed_compactions=1, max_compaction_requests=1),
        turns=("small start", big, "more filler words " * 40, "please finish"),
        context_length=64000,
        config_extra=(
            "platform_toolsets:\n  cli: [clarify]\n"
            "compression:\n  prepare_ahead: auto\n  threshold_tokens: 12050\n"
            "  protect_first_n: 0\n  protect_last_n: 2\n"
            "auxiliary:" + _NL + _S2 + "title_generation:" + _NL + _S4 + "enabled: false" + _NL
        ),
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["compaction_requests"] == 1
    assert result.metrics["prefix_break_count"] == 1


def _is_child_turn(body: dict[str, Any], marker: str) -> bool:
    if "delegate_task" in _called_names(body):
        return False
    return any(
        isinstance(m, dict) and m.get("role") == "user" and marker in str(m.get("content") or "")
        for m in body.get("messages") or []
    )


def _find_result_entry(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        if "exit_reason" in obj and "tokens" in obj:
            return obj
        for value in obj.values():
            found = _find_result_entry(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_result_entry(value)
            if found is not None:
                return found
    return None


def test_sp07_delegate_child_tokens_roll_into_lineage_ledger(tmp_path):
    marker = "CHILD-TASK-MARKER-SP07"

    def policy(body):
        if _is_child_turn(body, marker):
            if "terminal" not in _called_names(body):
                return ToolCall("terminal", {"command": "echo child-ok"})
            return Text("child done")
        if "delegate_task" not in _called_names(body):
            return ToolCall("delegate_task", {"tasks": [{"goal": marker + " say ok"}]})
        return Text("done")

    def verify(res):
        calls, results = all_tool_events(res.main)
        delegate_txt = next(r for tid, r in results.items() if calls[tid][0] == "delegate_task")
        assert "child done" in delegate_txt
        from hermes_state import SessionDB
        db = SessionDB(db_path=tmp_path / "home" / "state.db")
        try:
            usage = db.session_usage_breakdown("sp-sp07")
            assert usage["children"], usage
            child_tokens = sum(
                c["input_tokens"] + c["output_tokens"] + c["cache_read_tokens"] + c["cache_write_tokens"]
                for c in usage["children"].values())
            assert child_tokens > 0, usage
            lineage = db.session_lineage_usage("sp-sp07")
            assert lineage["total"]["api_calls"] > lineage["main"]["api_calls"]
        finally:
            db.close()
        assert res.metrics["mistakes_total"] == 0

    scenario = Scenario(
        name="sp07", policy=policy,
        budget=Budget(max_main_requests=4, max_tool_calls=2),
        verify=verify,
        inline_delegation=True,
        config_extra=_EAGER_TOOLS_CONFIG,
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 4


def test_sp07b_child_request_budget_soft_notice_and_hard_stop(tmp_path):
    marker = "CHILD-TASK-MARKER-SP07B"

    def policy(body):
        if _is_child_turn(body, marker):
            n = sum(1 for name in _called_names(body) if name == "terminal")
            return ToolCall("terminal", {"command": f"echo child-step-{n}"})
        if "delegate_task" not in _called_names(body):
            return ToolCall("delegate_task", {"tasks": [{"goal": marker + " run"}]})
        return Text("done")

    def verify(res):
        reminder_bodies = [b for b in res.main if "Delegation request budget" in json.dumps(b)]
        assert len(reminder_bodies) == 1, len(reminder_bodies)
        calls, results = all_tool_events(res.main)
        delegate_txt = next(r for tid, r in results.items() if calls[tid][0] == "delegate_task")
        entry = _find_result_entry(json.loads(delegate_txt))
        assert entry is not None, delegate_txt[:500]
        assert entry["exit_reason"] == "budget_exhausted", entry
        assert entry["truncated"] is True, entry
        assert entry["api_calls"] == 2, entry

    scenario = Scenario(
        name="sp07b", policy=policy,
        budget=Budget(max_main_requests=4, max_tool_calls=3),
        verify=verify,
        inline_delegation=True,
        config_extra=_EAGER_TOOLS_CONFIG + (
            "delegation:\n  child_soft_request_budget: 1\n  child_hard_request_budget: 2\n"
            "  child_budget_notice: true\n"
        ),
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 4




def _sp03_setup(ws: Path, home: Path) -> None:
    (ws / "emit.py").write_text(
        "print('START-MARKER')\n"
        "line = 'x' * 76\n"
        "for _ in range(2500):\n"
        "    print(line)\n"
        "print('END-MARKER')\n",
        encoding="utf-8",
    )


def test_sp03_large_terminal_output_is_bounded_with_recovery(tmp_path):
    py = f'"{sys.executable}"' if sys.platform == "win32" else shlex.quote(sys.executable)
    command = f"{py} emit.py"

    def step_terminal(body):
        if not _tool_results(body):
            return ToolCall("terminal", {"command": command, "timeout": 60, "token_kill": False})
        return None

    def step_read_archive(body):
        results = _tool_results(body)
        if len(results) != 1:
            return None
        match = re.search(r"Full output saved to: (.+)", results[0])
        assert match, f"recovery path missing from result: {results[0][:500]}"
        path = match.group(1).strip()
        return ToolCall("read_file", {"path": path, "offset": 1, "limit": 5})

    def verify(res):
        calls, results = all_tool_events(res.main)
        terminal_result = next(r for tid, r in results.items() if calls[tid][0] == "terminal")
        assert "<persisted-output>" in terminal_result
        assert "tokens" in terminal_result and "characters" in terminal_result and "lines" in terminal_result
        assert "--- head" in terminal_result and "--- tail" in terminal_result
        assert "START-MARKER" in terminal_result and "END-MARKER" in terminal_result
        match = re.search(r"Full output saved to: (.+)", terminal_result)
        assert match
        archive = Path(match.group(1).strip())
        assert archive.exists()
        assert "START-MARKER" in archive.read_text(encoding="utf-8")
        read_result = json.loads(next(r for tid, r in results.items() if calls[tid][0] == "read_file"))
        assert not read_result.get("error") and "content" in read_result
        assert res.metrics["mistakes_total"] == 0

    scenario = Scenario(
        name="sp03",
        policy=ShortestPath(step_terminal, step_read_archive),
        budget=Budget(
            max_main_requests=3,
            max_tool_calls=2,
            max_tool_result_tokens_peak=2000,
        ),
        setup=_sp03_setup,
        verify=verify,
    )
    result = run_scenario(scenario, tmp_path)
    assert result.metrics["main_requests"] == 3
    assert result.metrics["mistakes_total"] == 0
    assert result.metrics["prefix_breaks"] == []
