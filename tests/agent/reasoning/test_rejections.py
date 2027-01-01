"""Only an allowed list attributable to a wire control is evidence for recovery."""
import pytest

from agent.error_classifier import classify_api_error, FailoverReason
from agent.reasoning_effort import rejection_listed_efforts

SCREENSHOT = ("DeepSeek V4.1 reasoning_effort must be low, high, xhigh, max, "
              "or an integer within [1, 100] in chat_template_kwargs")


def classified(body, status=400):
    exc = ValueError("bad request")
    exc.status_code = status
    exc.body = body if isinstance(body, dict) else {"error": {"message": body}}
    return classify_api_error(exc, provider="custom", model="m").reason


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
