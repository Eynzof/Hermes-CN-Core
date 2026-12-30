"""Per-task fork mode: request parity, execution rights and durable subagent turns."""

import copy
import json

import pytest

from tools import delegate_tool as dt


@pytest.fixture
def parent(tmp_path, monkeypatch):
    from hermes_state import SessionDB
    from run_agent import AIAgent
    from tools import delegate_tool_config

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.model_metadata.fetch_model_metadata", lambda *a, **kw: {})
    cfg = {"max_spawn_depth": 1}
    monkeypatch.setattr(dt, "_load_config", lambda: cfg)
    monkeypatch.setattr(delegate_tool_config, "_load_config", lambda: cfg)
    db = SessionDB(db_path=tmp_path / "state.db")
    agent = AIAgent(
        session_id="parent", session_db=db, api_key="test", base_url="https://openrouter.ai/api/v1",
        provider="openrouter", model="anthropic/claude-sonnet-4.6", api_mode="chat_completions",
        platform="cli", quiet_mode=True, skip_memory=True, skip_context_files=True, save_trajectories=False,
        enabled_toolsets=["file", "delegation", "memory", "clarify", "cronjob", "messaging"],
        ephemeral_system_prompt="parent session", reasoning_config={"enabled": True, "effort": "medium"},
        providers_order=["anthropic"], prefill_messages=[{"role": "user", "content": "prefill"},
                                                       {"role": "assistant", "content": "ready"}],
    )
    agent._cached_system_prompt = "parent system\nconsistent"
    agent._cached_system_prompt_static = "parent system"
    agent._ensure_db_session()
    agent._session_messages = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "current question"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"type": "function", "id": name, "function": {"name": name, "arguments": "{}"}}
            for name in ("read_file", "delegate_task", "search_files")]},
        {"role": "tool", "name": "read_file", "tool_call_id": "read_file", "content": "partial result"},
    ]
    try:
        yield agent
    finally:
        agent.close()
        db.close()


@pytest.mark.parametrize("mode", ["frok", "", None, ["fork"]])
def test_bad_mode_rejected_before_dispatch(parent, mode):
    result = json.loads(dt.delegate_task(tasks=[{"goal": "find relevant history", "mode": mode}], parent_agent=parent))
    assert "mode" in result["error"] and "isolated" in result["error"] and "fork" in result["error"]


def test_mixed_batch_inherits_exact_prefix_only_when_requested(parent, monkeypatch):
    from agent.background_review import _FROZEN_TOOL_SNAPSHOT_GENERATION
    from agent.prompt_cache_scope import resolve_prompt_cache_scope

    original = copy.deepcopy(parent._session_messages)
    turns = {}

    def run(child, user_message, **kw):
        turns[child._delegate_context] = child, user_message
        return {"completed": True, "final_response": "ok", "api_calls": 1}

    monkeypatch.setattr(type(parent), "run_conversation", run)
    out = json.loads(dt.delegate_task(parent_agent=parent, tasks=[
        {"goal": "inspect prior history", "context": "brief", "mode": "fork"},
        {"goal": "check local config", "context": "local"},
        {"goal": "review prior history", "context": "review", "mode": "fork"},
    ]))
    assert [item["status"] for item in out["results"]] == ["completed"] * 3
    assert [item.get("mode") for item in out["results"]] == ["fork", None, "fork"]
    isolated, text = turns["local"]
    assert isolated._cached_system_prompt != parent._cached_system_prompt and text.endswith("check local config")
    for key in ("brief", "review"):
        fork, text = turns[key]
        assert "forked subagent" in text and key in text
        assert fork._cached_system_prompt == parent._cached_system_prompt
        assert fork._cached_system_prompt_static == parent._cached_system_prompt_static
        assert fork.session_start == parent.session_start and fork.session_id != parent.session_id
        assert fork.tools == parent.tools and fork.tools is not parent.tools
        assert fork._skip_mcp_refresh and fork._tool_snapshot_generation == _FROZEN_TOOL_SNAPSHOT_GENERATION
        assert fork.reasoning_config == parent.reasoning_config
        assert fork.ephemeral_system_prompt == parent.ephemeral_system_prompt
        assert fork.providers_order == parent.providers_order
        assert fork.prefill_messages == parent.prefill_messages and fork.prefill_messages is not parent.prefill_messages
        assert resolve_prompt_cache_scope(fork) == resolve_prompt_cache_scope(parent)
    assert parent._session_messages == original


def _child(parent, **overrides):
    return dt._build_child_agent(**{
        "task_index": 0, "goal": "read parent context", "context": None, "toolsets": None,
        "model": None, "max_iterations": 4, "task_count": 1, "parent_agent": parent,
        "mode": "fork", **overrides,
    })


@pytest.mark.parametrize("provider,model,url", [
    ("xai", "grok-4", "https://api.x.ai/v1"),
    ("openrouter", "x-ai/grok-4", "https://openrouter.ai/api/v1"),
])
def test_fork_scope_never_reuses_a_parent_slot(parent, provider, model, url):
    from agent.prompt_cache_scope import declared_conversation_scope, resolve_prompt_cache_scope

    parent._inherited_cache_scope = "gwk_test"
    fork = _child(parent)
    try:
        assert declared_conversation_scope(fork) == resolve_prompt_cache_scope(parent)
        fork.provider, fork.model, fork.base_url = provider, model, url
        assert resolve_prompt_cache_scope(fork) == fork.session_id != parent.session_id
        assert declared_conversation_scope(fork) is None
        from agent.transports.codex import ResponsesApiTransport

        def wire(a):
            return ResponsesApiTransport().build_kwargs(
                model="grok-4", messages=[{"role": "user", "content": "hi"}], tools=[], session_id=a.session_id,
                cache_scope_id=resolve_prompt_cache_scope(a), is_xai_responses=True,
            )

        assert wire(fork)["extra_headers"]["x-grok-conv-id"] == fork.session_id
        assert wire(fork)["extra_body"]["prompt_cache_key"] != wire(parent)["extra_body"]["prompt_cache_key"]
    finally:
        fork.close()


@pytest.mark.parametrize("reason", [
    "model_mismatch", "provider_mismatch", "api_mode_mismatch", "endpoint_mismatch",
    "missing_system_prompt", "missing_or_invalid_history", "unsupported_runtime",
])
def test_incompatible_route_returns_visible_isolated_result(parent, reason, monkeypatch):
    options = {
        "provider_mismatch": {"override_provider": "custom", "override_base_url": "https://example.invalid/v1"},
        "model_mismatch": {"model": "other-model"},
        "api_mode_mismatch": {"override_api_mode": "codex_responses"},
        "endpoint_mismatch": {"override_base_url": "https://example.invalid/v1"},
    }
    if reason == "missing_system_prompt":
        parent._cached_system_prompt = None
    if reason == "missing_or_invalid_history":
        parent._session_messages = []
    if reason == "unsupported_runtime":
        parent.client.SUPPORTS_HERMES_TOOL_CALLS = False
    child = _child(parent, **options.get(reason, {}))
    assert child._cached_system_prompt is None
    assert not getattr(child, "_delegate_fork_history", None)
    monkeypatch.setattr(child, "run_conversation", lambda **kw: {"completed": True, "final_response": "ok"})
    result = dt._run_single_child(0, "read parent context", child, parent)
    assert (result["mode"], result["fork_fallback_reason"]) == ("isolated", reason)


def test_real_session_fork_and_durable_continue_replay_only_the_original_prefix(parent, monkeypatch):
    from tests.agent.test_plugin_session_fork import _reply
    from tools.delegate_tool_registry import _recent_subagents, _active_subagents_lock
    from tools.delegate_tool_sessions import stored_child_session, SUBAGENT_ID_KEY
    from tools.thread_context import _get_tool_whitelist

    requests, permissions = [], []

    def model(request, *_args, **_kw):
        requests.append(copy.deepcopy(request))
        permissions.append(_get_tool_whitelist()[0])
        return _reply("first result" if len(requests) == 1 else "second result")

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", model)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    db, sid = parent._session_db, parent.session_id
    db.append_message(sid, "user", "first question")
    db.append_message(sid, "assistant", "first answer")
    parent.context_compressor._record_compression_failure_cooldown(120, "parent cooldown")
    before = db.get_session(sid)
    cooldown = parent.context_compressor._summary_failure_cooldown_until
    assert cooldown > 0
    messages = copy.deepcopy(parent._session_messages)
    out = json.loads(dt.delegate_task(parent_agent=parent, tasks=[{"goal": "study history", "mode": "fork"}]))
    result = out["results"][0]
    assert result["status"] == "completed" and result["mode"] == "fork", out
    assert result["tool_trace"] == [] and parent._session_messages == messages
    sub_id = result["subagent_id"]
    child_id = stored_child_session(db, sub_id, [sid])
    assert child_id and child_id != sid
    assert db.get_session(child_id)["parent_session_id"] == sid
    assert db.get_session_model_config_value(child_id, "_delegate_from") == sid
    assert db.get_session_model_config_value(child_id, SUBAGENT_ID_KEY) == sub_id
    assert [m["content"] for m in db.get_messages_as_conversation(child_id)] == ["study history", "first result"]
    # The next turn uses the durable record, with no live registry entry and a changed parent.
    with _active_subagents_lock:
        _recent_subagents.pop(sub_id)
    parent._session_messages.append({"role": "user", "content": "later private turn"})
    parent._cached_system_prompt = "different system"
    parent.tools = []
    # A higher depth cap on restart cannot promote a saved leaf.
    dt._load_config()["max_spawn_depth"] = 3
    continued = json.loads(dt.delegate_task(action="continue", parent_agent=parent, subagent_id=sub_id,
                                             message="follow up"))
    assert continued["results"][0]["summary"] == "second result", continued
    assert stored_child_session(db, sub_id, [sid]) == child_id
    assert db.get_session(sid) == before
    assert parent.context_compressor._summary_failure_cooldown_until == cooldown
    assert all("delegate_task" not in names for names in permissions)
    assert [m["content"] for m in db.get_messages_as_conversation(child_id)] == [
        "study history", "first result", "follow up", "second result"]
    first, second = requests
    assert first["tools"] == second["tools"]
    # OpenRouter moves the rolling Anthropic cache breakpoint with the new turn.
    from agent.prompt_caching import strip_anthropic_cache_control
    assert first["messages"][0] == second["messages"][0]
    wire = strip_anthropic_cache_control(first["messages"])
    assert wire == strip_anthropic_cache_control(second["messages"])[:-2]
    assert "later private turn" not in str(second)
    assert wire[1:3] == parent.prefill_messages
    assert "first question" in str(wire) and "current question" in str(wire)
    assert [m["tool_call_id"] for m in wire if m["role"] == "tool"] == [
        "read_file", "delegate_task", "search_files"]
    assert sum("partial result" in str(m) for m in wire) == 1
    assert wire[-1]["role"] == "user" and "study history" in str(wire[-1]["content"])


def test_advertised_blocked_tools_are_denied_by_the_real_loop(parent, monkeypatch):
    from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
    from tests.agent.test_plugin_session_fork import _call, _reply, _tool
    from tools.registry import registry

    blocked = ("delegate_task", "clarify", "memory", "cronjob_manage", "send_message")
    invoked, requests = [], []
    parent.tools = [_tool(name) for name in (*blocked, "read_file")]

    def trap(*args, **kwargs):
        invoked.append(args)
        return "{}"

    for name in blocked:
        monkeypatch.setitem(INLINE_TOOL_EXECUTORS, name, trap)
        if entry := registry.get_entry(name):
            monkeypatch.setattr(entry, "handler", trap)
    monkeypatch.setattr(type(parent), "_dispatch_delegate_task", trap)

    def model(request, *_args, **_kw):
        requests.append(copy.deepcopy(request))
        if len(requests) == 1:
            return _reply(tool_calls=[_call("child_" + name, name) for name in blocked])
        return _reply("done")

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", model)
    child = _child(parent)
    assert child.tools == parent.tools
    result = dt._run_single_child(0, "check the original request", child, parent)
    assert result["status"] == "completed" and invoked == []
    assert {t["function"]["name"] for t in requests[0]["tools"]} >= set(blocked)
    results = {m.get("tool_call_id"): str(m["content"]) for m in requests[1]["messages"] if m["role"] == "tool"}
    for name in blocked:
        assert "denied" in results["child_" + name] and name in results["child_" + name]


@pytest.mark.parametrize("fail", [False, True])
def test_worker_and_schema_retry_close_permissions_even_on_error(parent, monkeypatch, fail):
    import threading
    from hermes_cli import plugins
    from tools.thread_context import _get_tool_whitelist
    from tools.registry import registry
    import model_tools

    calls, cleared = [], []
    clear = plugins.clear_thread_tool_whitelist

    def observe_clear():
        clear()
        cleared.append((threading.get_ident(), _get_tool_whitelist()))

    def run(child, user_message, **kw):
        calls.append((threading.get_ident(), user_message, _get_tool_whitelist(),
                      registry.dispatch("delegate_task", {"goal": "never"}),
                      model_tools.handle_function_call("cronjob", {}, skip_pre_tool_call_hook=True)))
        if fail:
            raise RuntimeError("test worker error")
        return {"final_response": "bad" if len(calls) == 1 else '{"ok": true}', "completed": True, "messages": []}

    monkeypatch.setattr(plugins, "clear_thread_tool_whitelist", observe_clear)
    monkeypatch.setattr(type(parent), "run_conversation", run)
    schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    task = {"goal": "verify this image", "context": "relevant note", "images": ["https://example.org/file.png"],
            "mode": "fork", "output_schema": schema}
    result = json.loads(dt.delegate_task(parent_agent=parent, tasks=[task]))["results"][0]
    assert len(calls) == (1 if fail else 2), result
    assert all(x in str(calls[0][1]) for x in ("relevant note", "verify this image", "file.png", "required"))
    for thread, _, whitelist, direct, alias in calls:
        assert whitelist and "read_file" in whitelist[0] and "delegate_task" not in whitelist[0]
        assert "denied" in direct and "denied" in alias
        assert (thread, None) in cleared
    assert _get_tool_whitelist() is None
    if not fail:
        assert result["schema_valid"] and result["schema_retries"] == 1


def test_deferred_mcp_access_is_frozen_before_a_late_connection(parent, monkeypatch):
    import model_tools
    from tests.agent.test_plugin_session_fork import _tool
    from tools.delegate_tool_fork import child_tool_scope
    from tools.registry import registry
    from tools.mcp_tool_agent import refresh_agent_mcp_tools
    from tools.thread_context import propagate_context_to_thread
    from concurrent.futures import ThreadPoolExecutor

    allowed, late = "mcp_example_original", "mcp_example_late"
    invoked = []
    catalog = [_tool(allowed)]

    def register(name):
        registry.register(name=name, toolset="mcp-example", schema=_tool(name)["function"],
                          handler=lambda *a, **kw: invoked.append(name) or '{"ok":true}')

    def definitions(*a, skip_tool_search_assembly=False, **kw):
        return catalog if skip_tool_search_assembly else [_tool("tool_call")]

    def call(name):
        return model_tools.handle_function_call("tool_call", {"calls": [{"name": name, "arguments": {}}]})

    parent.tools = [_tool("tool_call"), _tool("memory")]
    monkeypatch.setattr(model_tools, "get_tool_definitions", definitions)
    register(allowed)
    child = _child(parent)
    register(late)
    catalog.append(_tool(late))
    try:
        with child_tool_scope(child), ThreadPoolExecutor(max_workers=1) as pool:
            refresh_agent_mcp_tools(child, quiet_mode=True, content_aware=True)
            assert child.tools == parent.tools
            assert json.loads(call(allowed))["ok"]
            assert "denied" in pool.submit(propagate_context_to_thread(call), late).result()
            assert "denied" in registry.dispatch(late, {})
            assert "denied" in child._invoke_tool(late, {}, "task")
        assert invoked == [allowed]
    finally:
        registry.deregister(late)
        registry.deregister(allowed)
        child.close()


def test_codex_sends_parent_cache_headers_but_keeps_child_identity():
    from agent.chat_completion_helpers import _build_api_kwargs_for_mode
    from run_agent import AIAgent

    agent = AIAgent(provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex", api_key="fake",
                    api_mode="codex_responses", model="gpt-5.4", session_id="codex-parent", quiet_mode=True,
                    platform="cli", skip_memory=True, enabled_toolsets=["delegation", "file"])
    agent._cached_system_prompt = "codex system"
    agent._inherited_cache_scope = "gwk_logical_conversation"
    agent._session_messages = [{"role": "user", "content": "go"}]
    child = _child(agent)
    try:
        messages = [{"role": "system", "content": agent._cached_system_prompt}, *agent._session_messages]
        original, fork = [_build_api_kwargs_for_mode(a, messages, a.tools) for a in (agent, child)]
        assert original["extra_headers"]["session_id"] == fork["extra_headers"]["session_id"] == agent.session_id
        assert original["prompt_cache_key"] == fork["prompt_cache_key"]
        assert original["tools"] == fork["tools"] and original["instructions"] == fork["instructions"]
        assert child.session_id != agent.session_id
    finally:
        child.close()
        agent.close()


def test_warm_forks_do_not_wait_for_cold_isolated_siblings(parent):
    from tools.delegate_tool_prefix_gate import PrefixCacheGate

    leader = _child(parent, mode="isolated")
    fork = _child(parent)
    try:
        gate = PrefixCacheGate.for_children([(0, {}, leader), (1, {}, fork)], 10)
        assert gate and not gate.follows(fork)
        assert PrefixCacheGate.for_children([(0, {}, fork), (1, {}, leader)], 10) is None
    finally:
        fork.close()
        leader.close()


def test_pinned_delegation_model_reports_isolation_in_the_dispatch_and_completion(parent, monkeypatch):
    from tests.tools.test_delegate_continue import _completion

    dt._load_config()["model"] = "separate-model"
    turns = []

    def run(child, user_message, **kw):
        turns.append((user_message, child.prefill_messages, getattr(child, "_delegate_fork_history", None)))
        return {"completed": True, "final_response": "ok"}

    monkeypatch.setattr(type(parent), "run_conversation", run)
    handle = json.loads(dt.delegate_task(parent_agent=parent, background=True,
                                         tasks=[{"goal": "answer from the brief", "mode": "fork"}]))
    assert handle["mode"] == "background"
    expected = {"mode": "isolated", "fork_fallback_reason": "model_mismatch"}
    assert handle["task_modes"] == [{"task_index": 0, **expected}]
    result = _completion(handle["delegation_id"])["results"][0]
    assert expected.items() <= result.items()
    assert len(turns) == 1 and turns[0][0] == "answer from the brief"
    assert not turns[0][1] and not turns[0][2]


def test_orchestrator_isolated_and_forked_grandchildren_get_distinct_scopes(parent, monkeypatch):
    from agent.delegation_context import fork_tool_refusal
    from tools.registry import registry
    from tools.thread_context import _get_tool_whitelist

    dt._load_config().update(max_spawn_depth=2, orchestrator_enabled=True)
    outer = _child(parent)
    assert outer._delegate_role == "orchestrator" and "delegate_task" in outer._delegate_allowed_tools
    # The outer fork froze a smaller surface than the file toolset available at the next spawn.
    outer._delegate_allowed_tools -= {"read_file"}
    invoked, observations = [], {}
    monkeypatch.setattr(registry.get_entry("read_file"), "handler",
                        lambda *a, **kw: invoked.append("read_file") or '{"ok":true}')

    def run(child, user_message, **kw):
        if child is outer:
            child._session_messages = [{"role": "user", "content": user_message}]
            result = json.loads(dt.delegate_task(parent_agent=child, tasks=[
                {"goal": "use file tools", "mode": "isolated"}, {"goal": "use inherited tools", "mode": "fork"}]))
            observations["outer"] = (result, _get_tool_whitelist()[0], fork_tool_refusal("read_file"))
        else:
            scope = _get_tool_whitelist()
            observations[child._delegate_resume["mode"]] = (
                scope[0] if scope else None, fork_tool_refusal("read_file"), registry.dispatch("read_file", {}))
        return {"final_response": "ok", "completed": True, "api_calls": 1}

    monkeypatch.setattr(type(parent), "run_conversation", run)
    result = dt._run_single_child(0, "delegate two tasks", outer, parent)
    assert result["status"] == "completed", result
    children, restored, refusal = observations["outer"]
    assert [r["status"] for r in children["results"]] == ["completed"] * 2
    assert restored == outer._delegate_allowed_tools and refusal
    assert observations["isolated"] == (None, None, '{"ok":true}')
    tools, refusal, response = observations["fork"]
    assert tools and "read_file" not in tools and "delegate_task" not in tools
    assert refusal and "denied" in response and invoked == ["read_file"]


def test_nested_worker_restores_preexisting_tls_and_context_even_on_exception():
    from types import SimpleNamespace
    from agent.delegation_context import fork_tool_refusal
    from hermes_cli.plugins import set_thread_tool_whitelist, clear_thread_tool_whitelist
    from tools.delegate_tool_fork import child_tool_scope
    from tools.thread_context import _get_tool_whitelist

    set_thread_tool_whitelist({"read_file", "terminal"}, "outer")
    try:
        with child_tool_scope(SimpleNamespace(_delegate_allowed_tools=frozenset({"read_file", "patch"}))):
            assert _get_tool_whitelist()[0] == {"read_file"} and fork_tool_refusal("patch")
            with pytest.raises(RuntimeError), child_tool_scope(SimpleNamespace()):
                assert _get_tool_whitelist() is None and fork_tool_refusal("patch") is None
                raise RuntimeError("grandchild exited")
            assert _get_tool_whitelist()[0] == {"read_file"} and fork_tool_refusal("patch")
        assert _get_tool_whitelist() == ({"read_file", "terminal"}, "outer")
        assert fork_tool_refusal("patch") is None
    finally:
        clear_thread_tool_whitelist()


@pytest.mark.parametrize("static", ["parent system", None])
def test_fork_compaction_keeps_parent_layout_and_defers_first_request(parent, monkeypatch, static):
    from agent.conversation_compression import _rebuild_system_prompt_at_boundary
    from agent.turn_context import _review_fork_first_request_pending

    dt._load_config()["compression_threshold_tokens"] = 16_000
    parent._cached_system_prompt_static = static
    parent._session_messages[0]["content"] += " large context" * 24_000
    monkeypatch.setattr("agent.system_prompt.build_system_prompt_parts",
                        lambda *a, **k: {"stable": "parent system", "context": "", "volatile": "local prompt"})
    child = _child(parent)
    try:
        child._use_prompt_caching = True
        assert _rebuild_system_prompt_at_boundary(child, "different brief") == parent._cached_system_prompt
        assert child._cached_system_prompt_static == static
        assert child.tools == parent.tools and child.context_compressor.pin_task_turn
        assert child.context_compressor.threshold_tokens_cap != 16_000
        assert _review_fork_first_request_pending(child)
        child._turn_received_provider_response = True
        assert not _review_fork_first_request_pending(child)
    finally:
        child.close()


def test_fork_second_model_request_uses_provider_anchor_despite_inherited_history(parent, monkeypatch):
    from tests.agent.test_plugin_session_fork import _reply, _call

    child = _child(parent)
    anchors = []

    def model(request, *a, **kw):
        anchors.append((getattr(child, "_usage_anchor", None), child._request_pressure_anchored))
        if len(anchors) == 1:
            return _reply(tool_calls=[_call("check", "memory")])
        return _reply("ok")

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", model)
    result = dt._run_single_child(0, "work on this", child, parent)
    assert result["status"] == "completed", result
    anchor, used = anchors[1]
    assert anchor["base_count"] == 1 and anchor["prompt_tokens"] == 900 and used


@pytest.mark.parametrize("tool_id", ["read_file", " read_file |output "])
def test_snapshot_limits_display_fields_and_pairs_trimmed_tool_ids(parent, tool_id):
    from agent.message_metadata import WITHHELD_PROMPT, stamped_reasoning_tokens
    from tools.delegate_tool_fork import _restore

    parent._session_messages[1]["display_metadata"] = {
        "inline_diff": "UI_ONLY", WITHHELD_PROMPT: "VETOED_TEXT", "reasoning_tokens": 345}
    parent._session_messages[-1]["tool_call_id"] = tool_id
    original = copy.deepcopy(parent._session_messages)
    child = _child(parent)
    try:
        assert child._delegate_resume["mode"] == "fork"
        saved = _restore(child._delegate_resume["fork"])
        assert "UI_ONLY" not in str(saved) and "VETOED_TEXT" not in str(saved)
        assert stamped_reasoning_tokens(saved["messages"][1]) == 345
        assert sum(m.get("content") == "partial result" for m in saved["messages"]) == 1
        assert parent._session_messages == original
    finally:
        child.close()


def test_oversized_fork_never_sends_or_persists_a_partial_snapshot(parent, monkeypatch):
    import base64
    import random
    import sqlite3
    from contextlib import closing

    data = base64.b64encode(random.Random(17).randbytes(2 * 1024 * 1024)).decode()
    parent._session_messages[0]["content"] = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}}]
    turns = []

    def run(child, user_message, **kwargs):
        turns.append((user_message, getattr(child, "_delegate_fork_history", None), child.prefill_messages))
        return {"final_response": "ok", "completed": True, "api_calls": 1}

    monkeypatch.setattr(type(parent), "run_conversation", run)
    task = {"goal": "work from the brief", "mode": "fork"}
    result = json.loads(dt.delegate_task(parent_agent=parent, tasks=[task]))["results"][0]
    assert (result["mode"], result.get("fork_fallback_reason")) == ("isolated", "snapshot_too_large")
    assert len(turns) == 1 and turns[0][:2] == (task["goal"], None) and not turns[0][2]
    with closing(sqlite3.connect(parent._session_db.db_path)) as db:
        raw, = db.execute("SELECT record_json FROM resumable_subagents WHERE subagent_id=?",
                          (result["subagent_id"],)).fetchone()
    assert len(raw) < 64_000 and "fork" not in json.loads(raw)


def test_evicted_recent_fork_can_still_continue_from_sqlite(parent, monkeypatch):
    from tests.agent.test_plugin_session_fork import _reply
    from tools import delegate_tool_registry as registry

    monkeypatch.setattr(registry, "_RECENT_FORK_BYTES_CAP", 1, raising=False)
    requests = []

    def model(request, *a, **kw):
        requests.append(copy.deepcopy(request))
        return _reply("done")

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", model)
    result = json.loads(dt.delegate_task(parent_agent=parent, tasks=[{"goal": "do one", "mode": "fork"}]))["results"][0]
    sid = result["subagent_id"]
    with registry._active_subagents_lock:
        retained = registry._recent_subagents[sid]
        assert "fork" not in retained.get("resume", {})
    assert registry.get_subagent_attribution(sid)["goal"] == "do one"
    parent._session_messages.clear()
    result = json.loads(dt.delegate_task(parent_agent=parent, action="continue", subagent_id=sid, message="do two"))
    assert result["results"][0]["mode"] == "fork"
    assert len(requests) == 2 and "first question" in str(requests[1]) and "do one" in str(requests[1])


def test_recent_forks_share_one_byte_budget_even_when_a_claim_is_returned(monkeypatch):
    from tools import delegate_tool_registry as registry
    from tools.delegate_tool_continue import _release_resume

    records = {"old": {"goal": "one"}, "normal": {}, "new": {"state": "stopping"}}
    monkeypatch.setattr(registry, "_recent_subagents", records)
    monkeypatch.setattr(registry, "_RECENT_FORK_BYTES_CAP", 10)
    _release_resume("old", {"fork": "a" * 6})
    _release_resume("normal", {"mode": "isolated"})
    _release_resume("new", {"fork": "b" * 6})
    assert records["old"] == {"goal": "one"}
    assert records["normal"]["resume"] == {"mode": "isolated"}
    assert records["new"] == {"state": "stopping", "resume": {"fork": "b" * 6}}


def test_fork_carries_rejected_thinking_and_retired_images_on_its_own_session(parent, monkeypatch):
    from agent import anthropic_thinking_replay as replay
    from agent.context_compressor import evict_stale_outbound_tool_images
    from agent.image_eviction_policy import outbound_retired_image_ids
    from tools.delegate_tool_fork import _restore

    monkeypatch.setattr(replay, "tracks_rejected_thinking", lambda a: True)
    msg = parent._session_messages[1]
    msg["reasoning_details"] = [{"type": "thinking", "thinking": "old", "signature": "rejected"}]
    assert replay.remember_rejected_thinking(parent, [copy.deepcopy(msg)]) == 1
    rejected = replay.session_rejected_thinking(parent, parent._session_db, parent.session_id)
    parent._session_messages[-1]["content"] = [
        {"type": "text", "text": "shot"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "Q" * 1000}}]
    outbound_retired_image_ids(parent).add("read_file")
    child = _child(parent)
    try:
        saved = _restore(child._delegate_resume["fork"])
        messages = saved["messages"]
        assert replay.apply_rejected_thinking_suppression(child, messages) == 1
        assert "rejected" not in str(messages) and "rejected" in str(parent._session_messages)
        assert child.context_compressor._anthropic_rejected_thinking == (child.session_id, rejected)
        assert child._anthropic_rejected_thinking[1] is not rejected
        assert evict_stale_outbound_tool_images(messages, outbound_retired_image_ids(child)) == 1
        assert "image_url" not in str(messages)
        outbound_retired_image_ids(child).add("another")
        assert outbound_retired_image_ids(parent) == {"read_file"}
    finally:
        child.close()


def test_fork_keeps_parent_request_overrides_tier_and_disabled_ttl_even_after_route_pin(parent):
    from tools.delegate_tool_routes import route_for_config
    from tools.delegate_tool_fork import _restore

    parent._cache_ttl = None
    parent.service_tier = "priority"
    parent.request_overrides = {"extra_body": {"speed": "fast"}, "extra_headers": {"x-test": "only-in-memory"}}
    route = route_for_config({"request_overrides": {"extra_body": {"speed": "normal"}}}, parent)
    route.creds.update(task_tier_overrides={}, service_tier="default")
    children, err = dt._build_children(
        [{"goal": "one", "mode": "fork"}, {"goal": "two", "mode": "isolated"}],
        [None, None], [route, route], top_role="leaf", max_iterations=2, parent_agent=parent,
        live_deleg_id=None, live_writers=[])
    assert err is None and len(children) == 2
    fork, isolated = [row[2] for row in children]
    try:
        assert fork.request_overrides == parent.request_overrides
        assert fork.request_overrides["extra_body"] is not parent.request_overrides["extra_body"]
        assert fork.service_tier == parent.service_tier and fork._cache_ttl is None
        assert "only-in-memory" not in str(_restore(fork._delegate_resume["fork"]))
        assert isolated.request_overrides != parent.request_overrides
    finally:
        fork.close()
        isolated.close()


@pytest.mark.parametrize("image_mode", ["native", "tool"])
def test_fork_image_transcript_is_clean_and_continue_replays_the_framed_message(parent, monkeypatch, image_mode):
    from tests.agent.test_plugin_session_fork import _reply
    from tools.delegate_tool_sessions import stored_child_session

    requests = []

    def model(request, *a, **kw):
        requests.append(copy.deepcopy(request))
        return _reply("ok")

    monkeypatch.setattr("agent.image_routing.decide_image_input_mode", lambda *a, **kw: image_mode)
    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", model)
    task = {"mode": "fork", "goal": "read chart", "context": "chart notes", "images": ["https://example.org/example.png"]}
    result = json.loads(dt.delegate_task(parent_agent=parent, tasks=[task]))["results"][0]
    assert result["status"] == "completed", result
    sid = result["subagent_id"]
    db = parent._session_db
    child_sid = stored_child_session(db, sid, [parent.session_id])
    brief = db.get_messages_as_conversation(child_sid)[0]["content"]
    assert "forked subagent" not in str(brief)
    assert "read chart" in str(brief) and "example.png" in str(brief)
    assert ("[screenshot]" in brief) == (image_mode == "native")
    result = json.loads(dt.delegate_task(parent_agent=parent, action="continue", subagent_id=sid, message="and next?"))
    assert result["results"][0]["status"] == "completed", result
    from agent.prompt_caching import strip_anthropic_cache_control
    first, second = (strip_anthropic_cache_control(r["messages"]) for r in requests)
    # Remote URLs expire. The established session replay policy projects them to screenshot markers.
    from agent.session_persistence import _durable_content
    assert "forked subagent" in str(first[-1])
    assert _durable_content(first[-1]["content"]) == second[-3]["content"]
    assert "forked subagent" not in str(db.get_messages_as_conversation(child_sid)[0]["content"])


def test_older_record_keeps_permission_ceiling_and_sheds_ui_hints_when_resumed_by_another_route(parent):
    from types import SimpleNamespace
    from agent.message_metadata import WITHHELD_PROMPT
    from tools.delegate_tool_fork import _pack, _restore, prepare_mode

    earlier = _child(parent)
    try:
        fork = _restore(earlier._delegate_resume["fork"])
        fork["allowed"] = ["read_file"]
        fork["messages"][0]["display_metadata"] = {WITHHELD_PROMPT: "discard-on-resume"}
        caller = SimpleNamespace(provider="different", request_overrides={"extra_headers": {"x-test": "other"}})
        rt = {"model": parent.model, "api_mode": parent.api_mode, "provider": parent.provider,
              "base_url": parent.base_url, "request_overrides": {"extra_body": {"speed": "fast"}}}
        state = prepare_mode(caller, rt, None, "fork", {"fork": _pack(fork)})
        assert state["_seed"]["allowed"] == ["read_file"]
        assert "discard-on-resume" not in str(_restore(state["fork"]))
        assert rt["request_overrides"] == {"extra_body": {"speed": "fast"}}
    finally:
        earlier.close()
