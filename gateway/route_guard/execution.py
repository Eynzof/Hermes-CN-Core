"""[CN-fork] P-209: guard a concrete primary before any inference, then report the served route."""
from __future__ import annotations

from gateway.route_guard.gates import active_claim, mismatch_result
from gateway.route_guard.view import endpoint, executed_route, execution_fields, route_values


def _matches(selected, actual):
    if actual["model"] != selected["model"] or actual["provider"] != selected["provider"]:
        return False
    url, mode = selected.get("base_url"), selected.get("api_mode")
    if not url or not mode:
        from hermes_cli.auth import PROVIDER_REGISTRY
        from hermes_cli.providers import TRANSPORT_TO_API_MODE, get_provider
        from hermes_cli.runtime_provider import _detect_api_mode_for_url
        provider = selected["provider"]
        definition = get_provider(provider, allow_network=False)
        builtin = PROVIDER_REGISTRY.get(provider)
        default = getattr(builtin, "inference_base_url", None) or getattr(definition, "base_url", "")
        url = url or endpoint(default)
        transport = getattr(definition, "transport", None)
        mode = mode or _detect_api_mode_for_url(url) or TRANSPORT_TO_API_MODE.get(transport, "chat_completions")
    return url == actual["base_url"] and mode == actual["api_mode"]


def _fallback_active(agent):
    return any(getattr(agent, key, False) is True for key in
               ("_pre_agent_fallback", "_provider_fallback_active", "_fallback_activated"))


def check_agent(agent, selected, config, *, resolved_fallback=None):
    """The retained agent can still hold last turn's provider or a primary in cooldown."""
    if getattr(agent, "_fallback_activated", False) is True:
        agent._restore_primary_runtime()
    if resolved_fallback is not None:
        # The primary failed authentication during resolution. Fence the actual fallback too.
        target = route_values(resolved_fallback["model"], resolved_fallback["runtime"], config)
        return _matches(target, executed_route(agent, config))
    primary = getattr(agent, "_primary_runtime", None)
    if _fallback_active(agent) and isinstance(primary, dict):
        return _matches(selected, route_values(primary.get("model"), primary, config))
    return _matches(selected, executed_route(agent, config))


def acquisition_failure(agent, resolved_model, resolved_runtime):
    claim = active_claim.get()
    if claim is None or claim.expected is None:
        return None
    config = claim.policy.effective(secrets=False, profile=claim.profile)[0]
    pre = getattr(agent, "_pre_agent_fallback", False) is True
    fallback = None
    if pre:
        primary = getattr(agent, "_pre_agent_primary_route", None)
        if not isinstance(primary, dict) or any(
                primary.get(key) != claim.route[key] for key in ("model", "provider", "base_url", "api_mode")):
            return mismatch_result(claim.route, claim.expected)
        fallback = {"model": resolved_model, "runtime": resolved_runtime}
    if not check_agent(agent, claim.route, config, resolved_fallback=fallback):
        return mismatch_result(claim.route, claim.expected)
    return None


def execution(agent, selected, config):
    actual = executed_route(agent, config)
    origin = None
    if _fallback_active(agent) and not _matches(selected, actual):
        origin = {k: selected[k] for k in ("model", "provider")}
    return execution_fields(actual, origin)


def execution_for_claim(agent):
    claim = active_claim.get()
    if claim is None or agent is None:
        return {}
    config = claim.policy.effective(secrets=False, profile=claim.profile)[0]
    return execution(agent, claim.route, config)


def sync_outcome(store, row, agent, runtime):
    """Separate the selected route from the billable runtime, including pre-agent fallback."""
    from persistence_assembly import Persistence

    claim = active_claim.get()
    config = dict(row.model_config)
    saved = dict(config.get("gateway_runtime") or {})
    model = agent.model
    if isinstance(store, Persistence):
        owner = store.bindings.lineage_owner(row.session_id)
        if claim is not None and owner != claim.sid:
            return row.model, config
        if claim is None and store.bindings.binding_marks(owner).policy:
            # A late legacy callback after adoption has no authority over this row.
            return row.model, config
    if claim is not None:
        primary = execution_fields(claim.route)["executed_route"]
        model = primary["model"] or row.model
        runtime = dict(primary, fallback_active=False)
        if not config.get("composer_override_profile"):
            config.update(primary)
    if _fallback_active(agent):
        if claim is None:
            runtime = saved if saved.get("provider") else runtime
            model = row.model or runtime.get("model")
        actual = execution_for_claim(agent).get("executed_route") or executed_route(agent, {})
        runtime.update(last_turn_fallback=actual, fallback_active=True)
    config["gateway_runtime"] = runtime
    return model, config


def managed_turn(agent, frame, run):
    import json
    request = json.loads(frame["policy"].get("request_json") or "{}")
    selected = request.get("claimed_route_v1")
    if not selected:
        return run()
    config = json.loads(frame["policy"]["config_json"])
    if request.get("expected_route_v1") is not None and not check_agent(agent, selected, config):
        return mismatch_result(selected, request["expected_route_v1"])
    result = run()
    result.update(execution(agent, selected, config))
    return result
