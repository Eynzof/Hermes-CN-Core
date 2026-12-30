"""CommandCode requires one stable, visible ASCII session header on each inference request."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import httpx
import pytest
from openai import Omit, OpenAI

from agent import auxiliary_client as aux
from agent import chat_completion_helpers as chat
from agent import portal_tags
from agent.opencode_affinity import merge_session_affinity_headers
from run_agent import AIAgent

_BASE = "https://api.commandcode.ai/provider/v1"
_HEADER = "CommandCode-Session-Id"
_MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def no_ambient_session():
    scope = portal_tags.set_affinity_scope(None)
    conversation = portal_tags.set_conversation_context(None)
    try:
        yield
    finally:
        portal_tags.reset_affinity_scope(scope)
        portal_tags.reset_conversation_context(conversation)


def _agent(provider, mode):
    model = "claude-sonnet-4-6" if mode == "anthropic_messages" else "gpt-5.5"
    return AIAgent(api_key="test-key", base_url=_BASE, model=model, provider=provider, api_mode=mode,
                   quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="session-1")


@pytest.mark.parametrize("provider", ["commandcode", " COMMANDCODE-Chat ", "commandcode-anthropic", "commandcode-claude"])
def test_provider_aliases_work_on_an_override_host(provider):
    kwargs = merge_session_affinity_headers({}, provider, "https://relay.example/v1", "turn")
    assert kwargs["extra_headers"] == {_HEADER: "turn"}


@pytest.mark.parametrize("host", [
    "evil-commandcode.ai", "evilcommandcode.ai", "api.commandcode.ai.evil.com",
    "api.commandcode.ai@evil.com", "other.example/commandcode.ai", "openrouter.ai", "[invalid",
])
def test_unrelated_endpoints_do_not_receive_a_session(host):
    kwargs = {"extra_headers": {"X-Other": "keep"}}
    assert merge_session_affinity_headers(kwargs, "custom", f"https://{host}/v1", "private") == {
        "extra_headers": {"X-Other": "keep"}}


@pytest.mark.parametrize("session", ["a", "~" * 256, "a" * 257, "会话", "a b", "a\r\nb", "a\x7f"])
def test_session_value_is_stable_and_safe(session):
    def value(key):
        return merge_session_affinity_headers({}, "custom", "https://COMMANDCODE.ai/v1", key)["extra_headers"][_HEADER]

    assert re.fullmatch(r"[!-~]{1,256}", value(session))
    assert value(session) == value(session) != value(session + "x")
    if session in ("a", "~" * 256):
        assert value(session) == session


def test_stateless_calls_have_distinct_oneshot_sessions():
    def request():
        return aux._build_call_kwargs("custom", "m", _MESSAGES, base_url=_BASE)["extra_headers"][_HEADER]

    first = request()
    assert re.fullmatch("oneshot-[0-9a-f]{16}", first)
    assert request() != first


@pytest.mark.parametrize("field", ["extra_headers", "default_headers"])
def test_pinned_header_is_not_duplicated(field):
    headers = {_HEADER.lower(): "manual", "X-Trace": "abc"}
    kwargs = {field: dict(headers)}
    assert merge_session_affinity_headers(kwargs, "commandcode", _BASE, "generated") == {field: headers}


@pytest.mark.parametrize("provider,mode", [
    ("commandcode", "chat_completions"), ("commandcode-anthropic", "anthropic_messages"),
    ("custom", "chat_completions"), ("custom", "codex_responses"), ("custom", "anthropic_messages"),
])
def test_main_and_auxiliary_share_one_conversation_across_transports(provider, mode):
    agent = _agent(provider, mode)
    assert chat.build_api_kwargs(agent, _MESSAGES)["extra_headers"][_HEADER] == "session-1"
    token = portal_tags.set_conversation_context("conversation-root")
    try:
        for _ in range(2):
            assert chat.build_api_kwargs(agent, _MESSAGES)["extra_headers"][_HEADER] == "conversation-root"
        for task in ("compression", "title_generation", "vision"):
            kwargs = aux._build_call_kwargs(provider, agent.model, _MESSAGES, base_url=_BASE, task=task)
            assert kwargs["extra_headers"][_HEADER] == "conversation-root"
    finally:
        portal_tags.reset_conversation_context(token)


def test_anthropic_iteration_summary_uses_the_same_session(monkeypatch):
    agent = _agent("commandcode-anthropic", "anthropic_messages")
    sent = {}
    monkeypatch.setattr(agent, "_interruptible_api_call", sent.update)
    monkeypatch.setattr(chat, "_summary_text", lambda *a, **k: "ok")
    chat._anthropic_summary_attempt(agent, _MESSAGES, "summary")(0)
    assert sent["extra_headers"][_HEADER] == "session-1"


@pytest.mark.parametrize("defaults,extra,expected", [
    ({}, {"X-Trace": "trace"}, "session-1"),
    ({_HEADER.lower(): "configured"}, {}, "configured"),
    ({_HEADER.lower(): "configured"}, {"X-Trace": "trace"}, "configured"),
    ({_HEADER.lower(): "configured"}, {_HEADER: "manual", "X-Trace": "trace"}, "manual"),
    ({_HEADER.lower(): "  "}, {"X-Trace": "trace"}, "session-1"),
    ({_HEADER.lower(): Omit()}, {}, "session-1"),
    ({_HEADER.lower(): "configured"}, {_HEADER: ""}, "configured"),
    ({}, {_HEADER: Omit()}, "session-1"),
    ({}, {_HEADER.lower(): "a", _HEADER: "b", "X-Trace": "trace"}, "b"),
])
def test_aux_headers_reach_the_sdk_once(monkeypatch, defaults, extra, expected):
    sent = []

    def record(request):
        sent.append(request.headers)
        return httpx.Response(200, json={"id": "test", "object": "chat.completion", "model": "m", "created": 0,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    with OpenAI(api_key="test-key", base_url=_BASE, default_headers=defaults,
                http_client=httpx.Client(transport=httpx.MockTransport(record))) as client:
        monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (client, "m"))
        runtime = {"provider": "commandcode", "model": "m", "base_url": _BASE, "session_id": "session-1"}
        aux.call_llm(task="title_generation", messages=_MESSAGES, main_runtime=runtime, extra_headers=extra)
    if "X-Trace" in extra:
        assert sent[0]["X-Trace"] == "trace"
    assert sent[0].get_list(_HEADER) == [expected]


@pytest.mark.parametrize("mode", ["chat_completions", "codex_responses", "anthropic_messages"])
def test_user_defaults_and_request_overrides_win_on_main(mode, monkeypatch):
    from hermes_cli import config

    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": {"default_headers": {_HEADER.lower(): "pin"}}})
    agent = _agent("custom", mode)
    client = agent._anthropic_client if mode == "anthropic_messages" else agent.client
    for expected in ("pin", "override"):
        if expected == "override":
            agent.request_overrides = {"extra_headers": {_HEADER: expected}}
        kwargs = chat.build_api_kwargs(agent, _MESSAGES)
        headers = {**client._custom_headers, **kwargs.get("extra_headers", {})}
        assert [v for k, v in headers.items() if k.lower() == _HEADER.lower()] == [expected]


def test_retry_preserves_attribution_and_affinity(monkeypatch):
    client = SimpleNamespace(base_url=_BASE)
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (client, "m"))
    _, kwargs = aux._prepare_same_provider_retry(
        task="compression", resolved_provider="custom", resolved_model="m", resolved_base_url=_BASE,
        resolved_api_key="test-key", resolved_api_mode=None, main_runtime=None, final_model="m",
        messages=_MESSAGES, temperature=None, max_tokens=None, tools=None, effective_timeout=30,
        effective_extra_body={}, reasoning_config=None, async_mode=False, extra_headers={"X-Trace": "abc"},
    )
    assert kwargs["extra_headers"]["X-Trace"] == "abc"
    assert re.fullmatch("oneshot-[0-9a-f]{16}", kwargs["extra_headers"][_HEADER])


def test_rebuilt_request_client_keeps_agent_defaults():
    agent = _agent("custom", "chat_completions")
    agent._client_kwargs["default_headers"] = {_HEADER.lower(): "pin"}
    agent.client = None
    kwargs = chat.build_api_kwargs(agent, _MESSAGES)
    assert _HEADER not in kwargs.get("extra_headers", {})


@pytest.mark.parametrize("provider", ["commandcode", "commandcode-anthropic", "commandcode-chat", "commandcode-claude"])
def test_auxiliary_task_with_inline_key_keeps_commandcode_on_override_host(monkeypatch, provider):
    cfg = {"provider": provider, "base_url": "https://relay.example/v1", "api_key": "test-key", "model": "m"}
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: cfg)
    resolved, model, base, _, _ = aux._resolve_task_provider_model("title_generation")
    kwargs = aux._build_call_kwargs(resolved, model, _MESSAGES, base_url=base)
    assert kwargs["extra_headers"][_HEADER].startswith("oneshot-")


@pytest.mark.parametrize("session", ["   ", "\t\r\n"])
def test_whitespace_sessions_are_independent_oneshots(session):
    def request():
        return merge_session_affinity_headers({}, "commandcode", _BASE, session)["extra_headers"][_HEADER]

    first = request()
    assert re.fullmatch("oneshot-[0-9a-f]{16}", first)
    assert request() != first


@pytest.mark.parametrize("value", ["", "   ", Omit(), "会话", "a\r\nb", "a\x7f", "a" * 257])
@pytest.mark.parametrize("source", ["extra_headers", "model.default_headers"])
def test_invalid_manual_sessions_fall_back_to_the_conversation(monkeypatch, value, source):
    headers = {_HEADER.lower(): value}
    kwargs = {}
    if source == "extra_headers":
        kwargs["extra_headers"] = headers
    else:
        monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: {"model": {"default_headers": headers}})
    merged = merge_session_affinity_headers(kwargs, "custom", _BASE, "valid-session")
    assert httpx.Headers(merged["extra_headers"]).get_list(_HEADER) == ["valid-session"]


@pytest.mark.parametrize("async_mode", [False, True])
def test_unavailable_primary_falls_back_to_commandcode_relay(monkeypatch, async_mode):
    entry = {"provider": "commandcode", "base_url": "https://relay.example/v1", "api_key": "test-key", "model": "m"}
    config = {"provider": "unavailable", "model": "other", "fallback_chain": [entry]}
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: config)
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (None, None))
    sent = []

    def record(client, request, **kwargs):
        sent.append(request)
        return httpx.Response(200, request=request, json={"id": "test", "object": "chat.completion", "model": "m",
            "created": 0, "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                       "finish_reason": "stop"}]})

    async def record_async(client, request, **kwargs):
        return record(client, request, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", record)
    monkeypatch.setattr(httpx.AsyncClient, "send", record_async)
    args = dict(task="title_generation", messages=_MESSAGES, main_runtime={"provider": "custom", "model": "m",
                                                                          "session_id": "main-session"})
    if async_mode:
        asyncio.run(aux.async_call_llm(**args))
    else:
        aux.call_llm(**args)
    assert [str(request.url) for request in sent] == ["https://relay.example/v1/chat/completions"]
    assert sent[0].headers.get_list(_HEADER) == ["main-session"]
