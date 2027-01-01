"""Turn-loop integration. Recovery belongs to TurnRetryState, never the session's configuration."""
from __future__ import annotations

from agent.i18n import t
from agent.reasoning.cache import first_notice
from agent.reasoning.recovery import Recovery, intent
from agent.reasoning.wire import Action, apply, effort, fingerprint, projection
from agent.reasoning_effort import EFFORT_LADDER, route_supported_efforts, v41_template
from agent.route_verdicts import reasoning_route, route_visit


def stage(agent, retry, body):
    """Record the shape after request middleware, then reconcile at the actual execution boundary."""
    if retry is None or agent.provider == "moa" or agent.api_mode == "codex_app_server":
        return None
    current = reasoning_route(agent)
    state = getattr(retry, "reasoning", None)
    if (not isinstance(state, Recovery) or state.key.route != current
            or retry.reasoning_visit != route_visit(agent)
            or (not state.retries and state.key.controls != fingerprint(projection(body, current)))):
        requested = intent(getattr(agent, "_wire_reasoning_config", None))
        state = Recovery.start(current, requested, body)
        retry.reasoning = state
        retry.reasoning_visit = route_visit(agent)
    return state


def _native(agent, body, current, action):
    """Recompute coupled sampling/output caps via the native builders, leaving replay intact."""
    if current.mode not in {"anthropic_messages", "bedrock_converse"} or action.context_only:
        return apply(body, current, action)
    cfg = {"enabled": True, "effort": action.level} if action.level else None
    out = apply(body, current, Action())
    if current.mode == "anthropic_messages":
        from agent.anthropic_adapter import _resolve_anthropic_messages_max_tokens, _thinking_kwargs

        model = body.get("model", agent.model)
        if (body.get("thinking") or {}).get("budget_tokens"):
            out.pop("temperature", None)
            ctx = getattr(getattr(agent, "context_compressor", None), "context_length", None)
            out["max_tokens"] = _resolve_anthropic_messages_max_tokens(agent.max_tokens, model, context_length=ctx)
        new = _thinking_kwargs(cfg, model, out["max_tokens"]) if cfg else {}
        if "output_config" in new:
            new["output_config"] = {**out.get("output_config", {}), **new["output_config"]}
        return {**out, **new}

    from agent.bedrock_adapter import build_converse_kwargs

    fresh = build_converse_kwargs(model=agent.model, messages=[], max_tokens=agent.max_tokens,
                                  reasoning_config=cfg, prompt_cache=False)
    extra = dict(out.get("additionalModelRequestFields", {}))
    if extra.get("anthropic_beta") == ["interleaved-thinking-2025-05-14"]:
        extra.pop("anthropic_beta")
    for name, value in fresh.get("additionalModelRequestFields", {}).items():
        extra[name] = {**extra.get(name, {}), **value} if isinstance(value, dict) else value
    out.pop("additionalModelRequestFields", None)
    if extra:
        out["additionalModelRequestFields"] = extra
    inference = dict(out.pop("inferenceConfig", {}))
    for name in ("temperature", "maxTokens", "topP"):
        inference.pop(name, None)
    inference.update(fresh.get("inferenceConfig", {}))
    if inference:
        out["inferenceConfig"] = inference
    return out


def preview(agent, retry, body):
    """Keep prompt-cache warming and request observers on the repaired request too."""
    state = stage(agent, retry, body)
    if state and state.action:
        return _native(agent, body, state.key.route, state.action)
    return body


def _applied_effort(state: Recovery) -> str | None:
    """Budget-only transports encode the chosen level as a token count."""
    return effort(state.sent) or (state.action.level if state.action and state.sent else None)


def prepare(agent, retry, body):
    state = stage(agent, retry, body)
    if not state:
        return body
    if state.pending and getattr(agent, "_interrupt_requested", False) is True:
        raise InterruptedError()
    result = state.prepare(body, project=lambda *args: _native(agent, *args))
    if state.action and not state.action.context_only:
        level = _applied_effort(state)
        agent._wire_reasoning_config = {"enabled": True, "effort": level} if level else None
    return result


def mark_delivery(retry):
    state = getattr(retry, "reasoning", None)
    if isinstance(state, Recovery):
        state.delivered = True


def recover(agent, classified, retry):
    retry.reasoning_mandatory_retry_visit = route_visit(agent)
    state = getattr(retry, "reasoning", None)
    fact = (classified.error_context or {}).get("reasoning_rejection")
    if not fact or not isinstance(state, Recovery) or state.key.route != reasoning_route(agent):
        return False
    allowed = route_supported_efforts(agent.provider, agent.model, agent.api_mode, agent.base_url)
    return state.reject(fact, cancelled=getattr(agent, "_interrupt_requested", False) is True,
                        allowed=allowed, v41=v41_template(agent.provider, agent.model, agent.base_url))


def _notice(requested, actual):
    if not actual:
        return t("reasoning_adjustment.omitted")
    if requested == "none":
        return t("reasoning_adjustment.floor")
    if requested not in EFFORT_LADDER:
        return t("reasoning_adjustment.auto", applied=t(f"reasoning_adjustment.{actual}"))
    return t("reasoning_adjustment.changed", requested=t(f"reasoning_adjustment.{requested}"),
             applied=t(f"reasoning_adjustment.{actual}"))


def completed(agent, retry, response, finish_reason):
    state = getattr(retry, "reasoning", None)
    if not isinstance(state, Recovery) or finish_reason not in ("stop", "tool_calls"):
        return
    if getattr(agent, "_interrupt_requested", False) is True or state.key.route != reasoning_route(agent):
        return
    requested = state.key.requested
    actual = _applied_effort(state)
    if not state.action and not (requested in EFFORT_LADDER and actual and requested != actual):
        return
    if getattr(response, "status", None) in ("failed", "incomplete", "cancelled"):
        return
    normalized = agent._get_transport().normalize_response(response)
    if not (normalized.tool_calls or (normalized.content or "").strip()):
        return
    state.accept()
    if (state.action and state.action.context_only) or (actual and requested == actual):
        return
    if getattr(agent, "is_subagent", False) or getattr(agent, "suppress_status_output", False):
        return
    if first_notice(agent.session_id or id(agent), state.key, actual):
        agent._emit_status_kind("reasoning_adjusted", _notice(requested, actual), origin="reasoning recovery")
