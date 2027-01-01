"""Per-destination state for auxiliary calls, including individual MoA seats."""
from __future__ import annotations

import re
from functools import partial
from types import SimpleNamespace

from agent.reasoning.cache import route
from agent.reasoning.recovery import NoDistinctRequest, Recovery, intent
from agent.reasoning.rejections import rejection
from agent.reasoning.wire import effort, projection
from agent.reasoning_effort import OPENAI_COMPAT_WIRE_EFFORTS


def responses_fields(kwargs, model, host, flags):
    """Translate both custom Chat and nested auxiliary settings through the Responses vocabulary."""
    from agent.transports.codex import _resolve_reasoning

    extra = kwargs.get("extra_body") or {}
    config = extra.get("reasoning")
    level = extra.get("reasoning_effort", kwargs.get("reasoning_effort"))
    if level:
        config = {"enabled": level != "none", "effort": level}
    fields = {"include": kwargs["include"]} if kwargs.get("include") else {}
    if not isinstance(config, dict):
        return fields
    effort, enabled = _resolve_reasoning(model, {
        "base_url": host, "reasoning_config": config, **flags._asdict(),
        "provider": "custom" if level else None,
    })
    if enabled and effort:
        fields["reasoning"] = {"effort": effort, "summary": "auto"}
        fields["include"] = ["reasoning.encrypted_content"]
    elif effort == "none" and not flags.is_xai_responses:
        fields["reasoning"] = {"effort": "none"}
    return fields


def native_config(kwargs):
    extra = kwargs.get("extra_body") or {}
    return kwargs.get("_reasoning_config") or extra.get("reasoning")


def _native_controls(body, current):
    config = native_config(body)
    if not isinstance(config, dict):
        return {}
    cap = body.get("max_tokens") or body.get("max_completion_tokens")
    if current.mode == "bedrock_converse":
        from agent.bedrock_adapter import build_converse_kwargs
        native = build_converse_kwargs(current.model, [], max_tokens=cap, reasoning_config=config, prompt_cache=False)
    else:
        from agent.anthropic_adapter import _thinking_kwargs
        native = _thinking_kwargs(config, current.model, cap or 0)
    return projection(native, current)


def _responses_controls(body, current, *, host, flags):
    return projection(responses_fields(body, current.model, host, flags), current)


def _adapter_mode(client, mode):
    from agent import auxiliary_client as aux
    if isinstance(client, (aux.CodexAuxiliaryClient, aux.AsyncCodexAuxiliaryClient)):
        return "codex_responses"
    if isinstance(client, (aux.AnthropicAuxiliaryClient, aux.AsyncAnthropicAuxiliaryClient)):
        return "anthropic_messages"
    if isinstance(client, (aux.BedrockAuxiliaryClient, aux.AsyncBedrockAuxiliaryClient)):
        return "bedrock_converse"
    return mode


def start(client, kwargs, provider, base_url, mode=None, config=None, key=None):
    credential = getattr(client, "api_key", None)
    host = str(base_url or getattr(client, "base_url", "") or "")
    mode = _adapter_mode(client, mode)
    current = route(provider, host, mode, kwargs.get("model"), credential if isinstance(credential, str) else key)
    requested = intent(config) if config else effort(projection(kwargs, current)) or "unset"
    measure = projection
    if mode == "codex_responses":
        from agent.codex_responses_adapter import classify_responses_route
        flags = classify_responses_route(SimpleNamespace(provider=None, base_url=host))
        measure = partial(_responses_controls, host=host, flags=flags)
        # The shim must continue requesting replay items after a rejected effort is omitted.
        include = responses_fields(kwargs, current.model, host, flags).get("include")
        if include:
            kwargs = {**kwargs, "include": include}
    elif mode in ("anthropic_messages", "bedrock_converse"):
        measure = _native_controls
    state = Recovery.start(current, requested, kwargs, measure=measure)
    return state, state.prepare(kwargs)


def fact_for(failure):
    # OpenAI shims can surface a plain RuntimeError with only the HTTP status prefix.
    verdict = failure.verdict
    if verdict.status_code == 400:
        return (verdict.error_context or {}).get("reasoning_rejection")
    error = failure.error
    text = str(error)[:4096]
    if verdict.status_code is None and re.match(r"^(?:error code:|http)\s*400\b", text, re.IGNORECASE):
        return rejection({}, text)
    if verdict.status_code == 422:
        # Preserve the old auxiliary unknown-field compatibility rung only.
        body = getattr(error, "body", None)
        fact = rejection(body if isinstance(body, dict) else {}, text)
        if fact and not fact.levels and not fact.required:
            return fact
    return None


def retry(state, failure, kwargs):
    from agent.auxiliary_client import _aux_interrupt_cancel_requested

    fact = fact_for(failure)
    if not fact:
        return None
    if getattr(failure.error, "_reasoning_delivered", False):
        # reject() still invalidates a stale cache hit before declining a replay.
        state.delivered = True
    if not state.reject(fact, cancelled=_aux_interrupt_cancel_requested(), allowed=OPENAI_COMPAT_WIRE_EFFORTS):
        return None
    try:
        return state.prepare(kwargs)
    except NoDistinctRequest:
        return None


def accept(state, response):
    from agent.auxiliary_client import _aux_interrupt_cancel_requested

    if not state.retries or _aux_interrupt_cancel_requested():
        return
    choices = getattr(response, "choices", None)
    if not choices or getattr(choices[0], "finish_reason", None) not in ("stop", "tool_calls"):
        return
    message = getattr(choices[0], "message", None)
    if getattr(message, "tool_calls", None) or str(getattr(message, "content", "") or "").strip():
        state.accept()


def mark_partial(error, accumulator=None):
    if (accumulator is None or accumulator.content_parts or accumulator.reasoning_parts
            or accumulator.tool_calls_acc or accumulator.reasoning_details):
        error._reasoning_delivered = True


def stream(open_request, aux, req, client, kwargs, task):
    """The stream may only be reopened before handoff. An unopened or abandoned stream earns no cache."""
    state, body = getattr(req, "reasoning", None), kwargs
    if not state or client is not req.client:
        state, body = start(client, kwargs, req.request_provider, req.base_info or req.resolved_base_url,
                            req.resolved_api_mode, key=req.resolved_api_key)
    while True:
        try:
            response = open_request(aux, client, body, req, task)
        except Exception as error:  # health: allow BLE001 -- re-raise unchanged unless this exact 400 is recoverable
            failure = aux._classify_failure(error, req.request_provider, client, body.get("model"))
            body = retry(state, failure, body)
            if body is None:
                raise
        else:
            if not state.retries:
                return response
            if hasattr(response, "choices"):
                accept(state, response)
                return response
            return _verified_stream(state, response)


def _verified_stream(state, stream):
    from agent.auxiliary_client import _aux_interrupt_cancel_requested

    useful = finished = False
    try:
        for chunk in stream:
            choices = getattr(chunk, "choices", None)
            if choices:
                delta = getattr(choices[0], "delta", None)
                useful |= bool((getattr(delta, "content", None) or "").strip() or getattr(delta, "tool_calls", None))
                finished |= getattr(choices[0], "finish_reason", None) in ("stop", "tool_calls")
            yield chunk
        if useful and finished and not _aux_interrupt_cancel_requested():
            state.accept()
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()
