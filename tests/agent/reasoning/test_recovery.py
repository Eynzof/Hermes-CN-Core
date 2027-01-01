"""The lifecycle of a repair is bounded by one client call and the owning route."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent.reasoning import recovery
from agent.reasoning.cache import Key, VerifiedCache, route
from agent.reasoning.recovery import Recovery
from agent.reasoning.rejections import Rejection
from agent.reasoning.turn import prepare, recover, completed, mark_delivery
from agent.reasoning.wire import Action, apply
from agent.turn_retry_state import TurnRetryState


def endpoint(**kwargs):
    return route(**{"provider": "custom", "base_url": "https://relay.invalid/v1",
                    "mode": "chat_completions", "model": "ns/m-1214", "credential": "unit", **kwargs})


def test_lru_hits_do_not_renew_ttl():
    clock = [0]
    cache = VerifiedCache(capacity=2, ttl=1800, clock=lambda: clock[0])
    a, b, c = (Key(endpoint(), level, 0) for level in ("none", "unset", "medium"))
    cache.put(a, "low")
    cache.put(b, "high")
    clock[0] = 1799
    assert cache.get(a) == "low"
    cache.put(c, "omit")
    assert cache.get(b) is None
    clock[0] = 1800
    assert cache.get(a) is None and cache.get(c) == "omit"


def test_credential_path_config_and_shape_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    r = endpoint()
    assert endpoint(base_url="https://RELAY.invalid:443/v1/") == r
    assert all(other != r for other in (
        endpoint(base_url="https://relay.invalid/other"), endpoint(base_url="https://other.invalid/v1"),
        endpoint(credential="other"), endpoint(provider="alias"), endpoint(mode="codex_responses"),
        endpoint(model="ns/m-1215"),
    ))
    (tmp_path / "config.yaml").write_text("agent: {}\n")
    assert r != endpoint()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "other"))
    assert r != endpoint()
    private = endpoint(base_url="https://user:password@relay.invalid/v1?token=private", credential="credential-secret")
    state = Recovery.start(private, "none", {"reasoning_effort": "none", "messages": [{"content": "private"}]})
    assert not any(word in repr(state.key) for word in ("password", "token", "private", "credential-secret"))
    state.prepare({"reasoning_effort": "none"})
    assert state.reject(Rejection("reasoning_effort"))
    assert "reasoning_effort" not in state.prepare({"reasoning_effort": "none"})
    assert recovery.VERIFIED.get(state.key) is None
    state.accept()
    assert recovery.VERIFIED.get(state.key) == Action()
    assert not Recovery.start(private, "unset", {"reasoning_effort": "none"}).action
    assert not Recovery.start(private, "none", {"think": False}).action
    cached = Recovery.start(private, "none", {"reasoning_effort": "none"})
    assert cached.prepare({"reasoning_effort": "none"}) == {}
    assert not cached.reject(Rejection("reasoning_effort"))
    assert recovery.VERIFIED.get(state.key) is None


def test_concurrent_copies_preserve_siblings_and_history():
    original = {"reasoning_effort": "max", "extra_body": {
        "reasoning_effort": "medium", "chat_template_kwargs": {"reasoning_effort": "medium", "preserve": 1},
        "routing": {"reasoning_effort": "not a control"}},
        "messages": [{"role": "assistant", "reasoning_content": "history", "signature": "s",
                      "cache_control": {"type": "ephemeral"}}],
        "prompt_cache_key": "cache", "tools": [{"properties": {"reasoning_effort": {}}}]}
    baseline = deepcopy(original)
    shared = endpoint()

    def send(index):
        state = Recovery.start(shared, "max", original)
        result = state.prepare(original)
        if result["extra_body"]["reasoning_effort"] == "medium":
            assert state.reject(Rejection("reasoning_effort", ("low", "high")))
            result = state.prepare(original)
        assert result["extra_body"]["reasoning_effort"] == "low"
        assert result["extra_body"]["routing"] == original["extra_body"]["routing"]
        assert result["extra_body"]["chat_template_kwargs"] == {"reasoning_effort": "low", "preserve": 1}
        assert all(result[k] == original[k] for k in ("messages", "tools", "prompt_cache_key"))
        state.accept()

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(send, range(32)))
    assert original == baseline


def test_context_rejection_is_surgical():
    body = {"reasoning": {"effort": "medium", "summary": "auto", "context": "all_turns"},
            "include": ["reasoning.encrypted_content"]}
    r = endpoint(mode="codex_responses")
    state = Recovery.start(r, "medium", body)
    state.prepare(body)
    assert state.reject(Rejection("reasoning.context"))
    assert state.prepare(body) == {**body, "reasoning": {"effort": "medium", "summary": "auto"}}


@pytest.mark.parametrize("body", [
    {"extra_body": {"reasoning": {"enabled": True, "effort": "medium"}, "provider": {"only": ["a"]}}},
    {"thinking": {"type": "enabled"}, "reasoning_effort": "medium"},
    {"extra_body": {"thinking": {"type": "adaptive"}, "reasoning_split": True}},
    {"extra_body": {"extra_body": {"google": {"thinking_config": {"thinking_level": "medium"}}}}},
    {"generationConfig": {"thinkingConfig": {"thinkingBudget": 1000, "includeThoughts": True}}},
    {"extra_body": {"enable_thinking": True, "thinking_level": "medium"}},
    {"_reasoning_config": {"enabled": True, "effort": "medium"}},
    {"reasoning": {"enabled": False}, "think": False},
])
def test_omit_after_adapter_injection(body):
    baseline = deepcopy(body)
    result = apply(body, endpoint(), Action())
    assert result in ({}, {"extra_body": {"provider": {"only": ["a"]}}}, {"extra_body": {"reasoning_split": True}})
    assert body == baseline


def stand_in(mode="chat_completions", model="m"):
    return SimpleNamespace(provider="custom", base_url="http://relay.invalid", api_mode=mode, api_key="test",
                           model=model, _wire_reasoning_config={"effort": "medium"}, max_tokens=4096,
                           session_id="session", _interrupt_requested=False)


def refuse(agent, retry, field="reasoning_effort", levels=("low", "high")):
    fact = Rejection(field, levels)
    return recover(agent, SimpleNamespace(error_context={"reasoning_rejection": fact}), retry)


def test_delivery_cancellation_and_invalid_responses_cannot_learn():
    body = {"reasoning_effort": "medium"}
    agent = stand_in()
    for stop in ("delivered", "cancelled", "empty", "invalid", "route_change"):
        retry = TurnRetryState()
        agent._interrupt_requested = False
        prepare(agent, retry, body)
        if stop == "delivered":
            mark_delivery(retry)
        agent._interrupt_requested = stop == "cancelled"
        if stop in {"delivered", "cancelled"}:
            assert not refuse(agent, retry)
            continue
        assert refuse(agent, retry)
        assert prepare(agent, retry, body)["reasoning_effort"] == "low"
        agent._get_transport = lambda: SimpleNamespace(normalize_response=lambda r: r)
        if stop == "route_change":
            agent.base_url += "/moved"
        response = SimpleNamespace(status="failed" if stop == "invalid" else "completed",
                                   tool_calls=[], content="" if stop == "empty" else "ok")
        completed(agent, retry, response, "stop")
        assert recovery.VERIFIED.get(retry.reasoning.key) is None


def test_tool_response_can_verify_and_announce_once():
    body = {"reasoning_effort": "medium"}
    agent = stand_in()
    notices = []
    agent._emit_status_kind = lambda kind, msg, **kw: notices.append((kind, msg))
    agent._get_transport = lambda: SimpleNamespace(normalize_response=lambda r: r)
    for turn in range(2):
        agent._wire_reasoning_config = {"effort": "medium"}
        retry = TurnRetryState()
        first = prepare(agent, retry, body)
        if not turn:
            assert refuse(agent, retry)
            first = prepare(agent, retry, body)
        assert first["reasoning_effort"] == "low"
        completed(agent, retry, SimpleNamespace(tool_calls=[object()], content=None), "tool_calls")
    assert [kind for kind, msg in notices] == ["reasoning_adjusted"]


def test_anthropic_and_bedrock_rebuild_dependent_budgets():
    from agent.anthropic_adapter import _thinking_kwargs
    from agent.bedrock_adapter import build_converse_kwargs

    model = "claude-sonnet-4-20250514"
    agent = stand_in("anthropic_messages", model)
    body = {"model": model, "output_config": {"format": {"type": "json_schema"}},
            **_thinking_kwargs({"effort": "medium"}, model, 4096)}
    retry = TurnRetryState()
    prepare(agent, retry, body)
    assert refuse(agent, retry, "thinking")
    changed = prepare(agent, retry, body)
    assert changed["thinking"]["budget_tokens"] < body["thinking"]["budget_tokens"]
    assert refuse(agent, retry, "thinking")
    omitted = prepare(agent, retry, body)
    assert "temperature" not in omitted and "thinking" not in omitted
    assert omitted["max_tokens"] == 4096 and omitted["output_config"] == body["output_config"]

    agent = stand_in("bedrock_converse", "amazon.nova-2-lite-v1:0")
    agent._wire_reasoning_config = {"effort": "high"}
    body = build_converse_kwargs(agent.model, [], max_tokens=4096, reasoning_config={"effort": "high"})
    retry = TurnRetryState()
    assert "inferenceConfig" not in prepare(agent, retry, body)
    assert refuse(agent, retry, "reasoningconfig.maxreasoningeffort", ("low", "medium"))
    changed = prepare(agent, retry, body)
    assert changed["inferenceConfig"]["maxTokens"] == 4096
    assert changed["additionalModelRequestFields"]["reasoningConfig"]["maxReasoningEffort"] == "medium"


def test_gemini_rest_path_matches_native_adapter_and_keeps_sampling():
    import json
    from agent.reasoning_effort import gemini_thinking_config

    config = gemini_thinking_config("gemini-4-neon", {"enabled": True, "effort": "medium"})
    original = {"extra_body": {"thinking_config": config, "max_output_tokens": 4000}}
    state = Recovery.start(endpoint(provider="gemini", model="gemini-4-neon"), "medium", original)
    state.prepare(original)
    fact = Rejection("thinkingconfig.thinkinglevel", ("low", "high"))
    assert state.reject(fact)
    wire = json.loads(json.dumps(state.prepare(original)["extra_body"]))
    assert wire["thinking_config"]["thinkingLevel"] == "low"
    assert state.reject(fact)
    assert state.prepare(original)["extra_body"] == {"max_output_tokens": 4000}
    assert config["thinkingLevel"] == "medium"


def test_native_auxiliary_dedup_measures_projected_budget():
    from agent.reasoning.auxiliary import start

    client = SimpleNamespace(api_key="fake")
    body = {"model": "amazon.nova-2-lite-v1:0", "extra_body": {"reasoning": {"effort": "max"}}}
    state, sent = start(client, body, "bedrock", "https://bedrock.invalid", "bedrock_converse")
    key = "additionalModelRequestFields.reasoningConfig.maxReasoningEffort"
    assert state.sent[key] == "high"
    assert state.reject(Rejection("reasoningconfig.maxreasoningeffort", ("xhigh",)))
    # Nova would encode xhigh as the same high it already refused.
    assert "extra_body" not in state.prepare(sent)
    assert not state.sent
    assert not state.reject(Rejection("reasoningconfig.maxreasoningeffort"))


def test_execution_override_reselects_cache_before_a_repair_is_applied():
    from agent.reasoning.turn import preview

    agent = stand_in(model="middleware")
    original = {"reasoning_effort": "medium", "messages": []}
    retry = TurnRetryState()
    prepare(agent, retry, original)
    assert refuse(agent, retry)
    assert prepare(agent, retry, original)["reasoning_effort"] == "low"
    retry.reasoning.accept()

    agent._wire_reasoning_config = {"effort": "medium"}
    retry = TurnRetryState()
    assert preview(agent, retry, original)["reasoning_effort"] == "low"
    changed = {**original, "extra_body": {"reasoning_effort": "high"}}
    assert prepare(agent, retry, changed) == changed
    assert retry.reasoning.sent == {"reasoning_effort": "high"}
    assert original["reasoning_effort"] == "medium"


def test_partial_auxiliary_rejection_evicts_without_resending_even_after_a_rung():
    from agent.auxiliary_client import _aggregate_chat_stream, _classify_failure
    from agent.auxiliary_error_policy import fallback_label
    from agent.reasoning.auxiliary import retry

    body = {"reasoning_effort": "medium"}
    dest = endpoint(model="partial-aux")
    state = Recovery.start(dest, "medium", body)
    state.prepare(body)
    assert state.reject(Rejection("reasoning_effort", ("low", "high")))
    state.prepare(body)
    state.accept()
    cached = Recovery.start(dest, "medium", body)
    assert cached.prepare(body)["reasoning_effort"] == "low"

    class InvalidEffort(Exception):
        status_code = 400
        body = {"error": {"param": "reasoning_effort", "message": "Unknown parameter"}}

    def chunks():
        delta = SimpleNamespace(content="partial")
        yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])
        raise InvalidEffort("Unknown parameter: reasoning_effort")

    with pytest.raises(InvalidEffort) as exc:
        _aggregate_chat_stream(chunks())
    failure = _classify_failure(exc.value, "custom", None, dest.model)
    assert retry(cached, failure, body) is None
    assert recovery.VERIFIED.get(cached.key) is None
    assert fallback_label(failure, rung_spent=True) is None


def test_budget_repair_reports_the_applied_level_and_not_omission(monkeypatch):
    from agent.anthropic_adapter import _thinking_kwargs

    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    agent = stand_in("anthropic_messages", "claude-sonnet-4-20250514")
    agent.session_id = "budget-level"
    notices = []
    agent._emit_status_kind = lambda kind, msg, **kw: notices.append((kind, msg))
    agent._get_transport = lambda: SimpleNamespace(normalize_response=lambda r: r)
    body = {"model": agent.model, **_thinking_kwargs({"effort": "medium"}, agent.model, 4096)}
    retry = TurnRetryState()
    prepare(agent, retry, body)
    assert refuse(agent, retry, "thinking")
    lowered = prepare(agent, retry, body)
    assert lowered["thinking"]["budget_tokens"] < body["thinking"]["budget_tokens"]
    completed(agent, retry, SimpleNamespace(tool_calls=[], content="ok"), "stop")
    assert notices == [("reasoning_adjusted", "当前模型不支持「中」，已自动改用「低」。")]
    assert agent._wire_reasoning_config == {"enabled": True, "effort": "low"}


def test_cache_invalidation_back_to_requested_effort_is_silent():
    agent = stand_in(model="restored-effort")
    notices = []
    agent._emit_status_kind = lambda kind, msg, **kw: notices.append((kind, msg))
    agent._get_transport = lambda: SimpleNamespace(normalize_response=lambda r: r)
    body = {"reasoning_effort": "medium"}
    response = SimpleNamespace(tool_calls=[], content="ok")
    first = TurnRetryState()
    prepare(agent, first, body)
    assert refuse(agent, first)
    assert prepare(agent, first, body)["reasoning_effort"] == "low"
    completed(agent, first, response, "stop")
    assert len(notices) == 1

    agent._wire_reasoning_config = {"effort": "medium"}
    retry = TurnRetryState()
    assert prepare(agent, retry, body)["reasoning_effort"] == "low"
    assert refuse(agent, retry, levels=("medium", "high"))
    assert prepare(agent, retry, body) == body
    completed(agent, retry, response, "stop")
    assert len(notices) == 1
