"""Custom and native routes can serve the same model with different vocabularies."""
import pytest

from agent.reasoning_effort import session_effort_wire
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.transports.codex import ResponsesApiTransport
from providers import get_provider_profile


def build(model, effort, provider="custom:relay", url="https://relay.invalid/v1"):
    args = dict(model=model, messages=[{"role": "user", "content": "hello"}],
                reasoning_config={"enabled": True, "effort": effort} if effort else None,
                provider=provider, base_url=url)
    return (ChatCompletionsTransport().build_kwargs(**args, provider_profile=get_provider_profile(provider)),
            ResponsesApiTransport().build_kwargs(**args))


@pytest.mark.parametrize("model", ["deepseek-v4.1-flash", "Pro/DeepSeek/DeepSeek-V4.1-Flash-1214",
                                   "ns/deepseek-v4-1-flash-261214", "deepseek-v4.1-flash-2026-12-14"])
@pytest.mark.parametrize("ask,expected", [(None, None), ("minimal", "low"), ("low", "low"), ("medium", "high"),
                                          ("high", "high"), ("xhigh", "xhigh"), ("max", "max"), ("ultra", "max")])
def test_v41_custom(model, ask, expected):
    chat, responses = build(model, ask)
    assert chat.get("reasoning_effort") == responses.get("reasoning", {}).get("effort") == expected
    assert session_effort_wire(ask, "custom:relay", model, base_url="https://relay.invalid/v1") == (expected or "")
    if not ask:
        assert "reasoning" not in responses


@pytest.mark.parametrize("model", ["deepseek-v4.10-flash", "deepseek-v4-pro", "deepseek-v3.2", "deepseek-r1",
                                   "deepseek-flash", "deepseek-v4.1-flash-fast", "deepseek-v4.1-flash-123"])
def test_no_guess_on_other_families(model):
    chat, responses = build(model, "medium")
    assert chat["reasoning_effort"] == responses["reasoning"]["effort"] == "medium"


def test_native_routes_preserve_their_own_contracts(monkeypatch):
    model = "deepseek-v4.1-flash"
    assert build(model, "medium", "deepseek", "https://api.deepseek.com")[0]["reasoning_effort"] == "medium"
    assert build(model, None, "deepseek", "https://api.deepseek.com")[0]["extra_body"]["thinking"]["type"] == "enabled"
    assert build("gpt-5.5", None, "custom", "https://api.openai.com/v1")[1]["reasoning"]["effort"] == "medium"
    monkeypatch.setattr("agent.reasoning_effort.declared_reasoning_efforts", lambda *a: ("low", "medium", "high"))
    chat, responses = build(model, "medium")
    assert chat["reasoning_effort"] == responses["reasoning"]["effort"] == "medium"
