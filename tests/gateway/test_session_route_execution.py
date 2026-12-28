"""[CN-fork] P-209: check the resolved primary, then the actual acquired transport."""
import json
from types import SimpleNamespace

import pytest

from gateway.route_guard.execution import acquisition_failure, managed_turn
from gateway.route_guard.gates import Claim, claim_scope
from gateway.route_guard.view import resolve_effective_session_route
from gateway.session_policy import build_policy


def claim_for(config):
    policy = build_policy({"source": "gui", "toolsets": [], "model": config["model"]["default"]}, config)
    route = resolve_effective_session_route("test-sid", policy, None)
    return Claim("test-sid", policy, None, route, route["token"])


@pytest.mark.parametrize(("provider", "env", "base_url", "mode"), [
    ("auto", None, "https://example.invalid/auto/v1", "chat_completions"),
    ("kimi-coding", "KIMI_BASE_URL", "https://api.kimi.com/coding", "anthropic_messages"),
    ("zai", "GLM_BASE_URL", "https://example.invalid/glm/v1", "chat_completions"),
    ("anthropic", "ANTHROPIC_BASE_URL", "https://example.invalid/claude", "anthropic_messages"),
    ("deepseek", "DEEPSEEK_BASE_URL", "https://example.invalid/deepseek/v1", "chat_completions"),
])
def test_resolved_provider_defaults_are_bound_before_agent_reuse(monkeypatch, provider, env, base_url, mode):
    from hermes_cli.runtime_provider import frozen_runtime_config, resolve_runtime_provider
    model = "kimi-for-coding" if provider == "kimi-coding" else "test-model"
    config = {"model": {"provider": provider, "default": model}}
    claim = claim_for(config)
    if env:
        monkeypatch.setenv(env, base_url)
    options = {}
    if provider == "auto":
        options = {"explicit_api_key": "fixture-key", "explicit_base_url": base_url}
    else:
        key = {"zai": "GLM", "kimi-coding": "KIMI"}.get(provider, provider.upper())
        monkeypatch.setenv(key + "_API_KEY", "fixture-key")
    with frozen_runtime_config(config):
        result = resolve_runtime_provider(requested=provider, target_model=model, **options)
    runtime = {key: result[key] for key in ("provider", "base_url", "api_mode")}
    assert runtime["provider"] != "auto"
    assert (runtime["base_url"].rstrip("/"), runtime["api_mode"]) == (base_url, mode)
    with claim_scope(claim):
        agent = SimpleNamespace(model=model, **runtime)
        assert acquisition_failure(agent, model, runtime) is None
        for drift in ({"provider": "moa"}, {"base_url": "https://wrong.invalid/v1"},
                      {"api_mode": "unknown"}, {"model": "other"}):
            stale = SimpleNamespace(**(vars(agent) | drift))
            refusal = acquisition_failure(stale, model, runtime)
            assert refusal["code"] == 4009 and refusal["api_calls"] == 0
        # A stale resolver and an agent agreeing with it must also be refused.
        agent.model = "changed"
        assert acquisition_failure(agent, "changed", runtime)["code"] == 4009


def test_resolution_cannot_override_an_explicit_endpoint_or_mode():
    config = {"model": {"provider": "custom", "default": "p", "base_url": "https://primary.invalid/v1",
                        "api_mode": "chat_completions"}}
    claim = claim_for(config)
    with claim_scope(claim):
        for drift in ({"provider": "anthropic"}, {"base_url": "https://other.invalid"}, {"api_mode": "responses"}):
            runtime = dict(provider="custom", base_url="https://primary.invalid/v1", api_mode="chat_completions") | drift
            refusal = acquisition_failure(SimpleNamespace(model="p", **runtime), "p", runtime)
            assert refusal["code"] == 4009 and refusal["api_calls"] == 0


def test_managed_pre_agent_fallback_requires_the_claimed_primary():
    config = {"model": {"provider": "anthropic", "default": "p"},
              "fallback_model": {"provider": "deepseek", "model": "secondary"}}
    claim = claim_for(config)
    frame = {"policy": {"config_json": json.dumps(config), "request_json": json.dumps(
        {"claimed_route_v1": claim.route, "expected_route_v1": claim.expected})}}
    agent = SimpleNamespace(model="secondary", provider="deepseek", api_mode="chat_completions",
                            base_url="https://example.invalid/v1", _pre_agent_fallback=True,
                            _pre_agent_primary_route=claim.route)
    calls = []
    result = managed_turn(agent, frame, lambda: calls.append(agent.model) or {"completed": True})
    assert calls == ["secondary"]
    assert result["executed_route"]["model"] == "secondary"
    assert result["fallback_from"] == {"model": "p", "provider": "anthropic"}
    for invalid in (None, dict(claim.route, model="wrong")):
        agent._pre_agent_primary_route = invalid
        refused = managed_turn(agent, frame, lambda: pytest.fail("unverified primary"))
        assert refused["code"] == 4009 and refused["api_calls"] == 0
