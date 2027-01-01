"""Only an allowed list attributable to a wire control is evidence for recovery."""
import json

import pytest

from agent.error_classifier import classify_api_error, FailoverReason
from agent.reasoning_effort import rejection_listed_efforts

SCREENSHOT = ("DeepSeek V4.1 reasoning_effort must be low, high, xhigh, max, "
              "or an integer within [1, 100] in chat_template_kwargs")


def _verdict(body, status=400, provider="custom", summary="bad request"):
    exc = ValueError(summary)
    exc.status_code = status
    exc.body = body if isinstance(body, dict) else {"error": {"message": body}}
    return classify_api_error(exc, provider=provider, model="m")


def classified(body, status=400):
    return _verdict(body, status).reason


@pytest.mark.parametrize("message, expected", [
    (SCREENSHOT, ("low", "high", "xhigh", "max")),
    ("reasoning_effort must be one of [low, high, high] when enabled, max", ("low", "high")),
    ("reasoning.effort must be one of: 'low', 'high', or 'max'.", ("low", "high", "max")),
    ("reasoning_effort supported levels: low, high; temperature: max", ("low", "high")),
    ("reasoning_effort must be 'none' when enable_thinking is false", ()),
    ("reasoning_effort must be low-latency", ()),
    ("reasoning_effort not supported: ['low', 'high']", ()),
    ("unsupported levels: low, high", ()),
])
def test_list_boundaries(message, expected):
    assert rejection_listed_efforts(message) == expected


@pytest.mark.parametrize("body", [
    SCREENSHOT,
    {"error": {"param": "reasoning_effort", "message": SCREENSHOT}},
    {"detail": [{"loc": ["body", "chat_template_kwargs", "reasoning_effort"], "type": "extra_forbidden"}]},
    {"error": {"details": [{"fieldViolations": [{"field": "generationConfig.thinkingConfig.thinkingLevel",
                                                 "description": "must be one of low, high"}]}]}},
    {"error": {"code": "invalid_reasoning_effort", "supported": ["low", "high"]}},
])
def test_recoverable_400(body):
    assert classified(body) == FailoverReason.reasoning_mandatory


@pytest.mark.parametrize("body", [
    {"error": {"param": "tools[0].parameters.reasoning_effort", "message": SCREENSHOT}},
    {"detail": [{"loc": ["body", "messages", 1, "reasoning_effort"], "msg": "Extra inputs are not permitted"}]},
    {"error": {"param": "temperature", "message": "reasoning_effort not supported"}},
    {"error": {"input": {"reasoning_effort": "unknown"}, "message": "Extra inputs are not permitted"}},
    {"error": {"param": "reasoning_effort", "message": "must be low-latency"}},
    {"error": {"param": "reasoning_effort", "message": "unsupported levels: high, medium"}},
    "reasoning_effort unsupported levels: high, medium",
    "reasoning_effort was enabled; temperature must be one of low, high",
    "reasoning_effort is high. Invalid message history: thinking is unsupported",
    "Unknown parameter: verbosity",
    "unsupported parameter: temperature, request body: {'reasoning_effort': 'low'}",
    "Invalid request: tool_schema has unknown parameter reasoning_effort",
    {"error": {"message": "invalid request", "details": [{"fieldViolations": [
        {"field": "messages[0].content", "description": SCREENSHOT}]}]}},
    "reasoning_effort not supported: ['max']",
    "reasoning_effort must be low-latency",
    "reasoning_effort must be 'none' when enable_thinking is false",
    "Invalid tool schema: reasoning_effort not supported",
    "tool arguments JSON error: unknown parameter reasoning_effort",
    "messages[1].thinking.signature is not supported",
    "maximum context length exceeded, unknown parameter reasoning_effort",
    "Invalid image: reasoning_effort is not supported",
    "content policy violation: reasoning_effort is not supported",
    "Unrecognized request argument supplied: chat_template_kwargs",
])
def test_unrelated_validation_errors(body):
    assert classified(body) != FailoverReason.reasoning_mandatory


@pytest.mark.parametrize("status", [401, 403, 422, 429, 500, 503, None])
def test_no_reasoning_recovery_for_other_status_codes(status):
    assert classified(SCREENSHOT, status) != FailoverReason.reasoning_mandatory


def _rejected(body, provider="custom"):
    verdict = _verdict(body, provider=provider)
    assert verdict.reason == FailoverReason.reasoning_mandatory
    return verdict.error_context["reasoning_rejection"]


@pytest.mark.parametrize("message, field, levels", [
    ("Unsupported parameter: reasoning_effort.", "reasoning_effort", ()),
    ("Unknown parameter: reasoning_effort.", "reasoning_effort", ()),
    ("Unrecognized request argument supplied: reasoning_effort.", "reasoning_effort", ()),
    ("This model does not support reasoning_effort.", "reasoning_effort", ()),
    ("This model does not support thinking.", "thinking", ()),
    ("Invalid value 'medium' for reasoning_effort. Supported values are: 'low', 'high', 'max'.",
     "reasoning_effort", ("low", "high", "max")),
    ("Invalid value for reasoning.effort. Must be one of low, high.", "reasoning.effort", ("low", "high")),
])
def test_sentence_ending_period_delimits_a_control(message, field, levels):
    fact = _rejected({"error": {"message": message}})
    assert (fact.field, fact.levels) == (field, levels)
    for other in ("thinking.signature", "reasoning.content", "request.reasoning_effort", "reasoning_effort.foo"):
        assert classified(message.replace(field, other)) != FailoverReason.reasoning_mandatory


@pytest.mark.parametrize("message", [
    "Invalid reasoning_effort: medium",
    "Invalid value 'medium' for reasoning_effort",
    'Invalid value "medium" for reasoning_effort',
    "Invalid value 'medium' for parameter `reasoning_effort`",
    "reasoning_effort is invalid",
    "'reasoning_effort' is invalid",
])
def test_invalid_value_must_name_the_rejected_control(message):
    assert _rejected({"message": message}).field == "reasoning_effort"
    assert classified(message.replace("reasoning_effort", "quality") + " while using reasoning_effort") != (
        FailoverReason.reasoning_mandatory
    )


@pytest.mark.parametrize("body, expected", [
    ({"detail": "Unknown parameter: 'reasoning_effort'"}, ()),
    ({"detail": {"message": "Unknown parameter: 'reasoning_effort'"}}, ()),
    ({"detail": "DeepSeek V4.1 reasoning_effort must be low, high, xhigh, max"}, ("low", "high", "xhigh", "max")),
    ({"error": "Unknown parameter: 'reasoning_effort'"}, ()),
    ({"message": "Unsupported parameter: reasoning_effort.", "detail": {"request_id": "abc"}}, ()),
])
def test_relay_error_envelopes(body, expected):
    fact = _rejected(body)
    assert (fact.field, fact.levels, fact.v41) == ("reasoning_effort", expected, bool(expected))
    assert classified({**body, "param": "messages[0].content"}) != FailoverReason.reasoning_mandatory


@pytest.mark.parametrize("message, required", [
    ("Reasoning is mandatory for this endpoint and cannot be disabled.", True),
    (SCREENSHOT, False),
])
@pytest.mark.parametrize("wrapped", [False, True], ids=["text", "json"])
def test_openrouter_provider_error_envelope(message, required, wrapped):
    raw = json.dumps({"error": {"message": message}}) if wrapped else message
    error = {"message": "Provider returned error", "metadata": {"raw": raw}}
    fact = _rejected({"error": error}, provider="openrouter")
    assert fact.required is required
    assert fact.levels == (() if required else ("low", "high", "xhigh", "max"))
    assert fact.v41 is not required
    outer = {**error, "param": fact.field}
    named = _rejected({"error": outer}, provider="openrouter")
    assert (named.required, named.levels) == (fact.required, fact.levels)
    unrelated = {**error, "param": "tools[0].function"}
    assert classified({"error": unrelated}) != FailoverReason.reasoning_mandatory
    assert classified({"error": {**error, "message": "Unrelated error"}}) != FailoverReason.reasoning_mandatory
    echoed = {"raw": json.dumps({"request": {"input": message}})}
    reflected = _verdict({"error": {**error, "metadata": echoed}}, summary=message)
    assert reflected.reason != FailoverReason.reasoning_mandatory
    inner = {"raw": json.dumps({"error": {"param": "messages[0].content", "message": message}})}
    assert classified({"error": {**error, "metadata": inner}}) != FailoverReason.reasoning_mandatory


@pytest.mark.parametrize("body, field, expected", [
    ({"error": {"message": "output_config.effort: Input should be 'low', 'medium', 'high' or 'max'"}},
     "output_config.effort", ("low", "medium", "high", "max")),
    ({"detail": [{"loc": ["body", "reasoning_effort"], "type": "literal_error", "input": "medium",
                  "msg": "Input should be 'low', 'high', 'xhigh' or 'max'"}]},
     "reasoning_effort", ("low", "high", "xhigh", "max")),
])
def test_literal_error_uses_only_the_allowed_levels(body, field, expected):
    fact = _rejected(body)
    assert (fact.field, fact.levels) == (field, expected)
    assert classified("thinking should be enabled") != FailoverReason.reasoning_mandatory
    assert classified("reasoning_effort should be 'none' when enable_thinking is false") != (
        FailoverReason.reasoning_mandatory
    )
