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
