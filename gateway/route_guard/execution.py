"""[CN-fork] P-209: guard a concrete primary before any inference, then report the served route."""
from __future__ import annotations

from gateway.route_guard.gates import active_claim, mismatch_result
from gateway.route_guard.view import executed_route, execution_fields, route_values


def _matches(selected, actual):
    # [CN-fork] P-209: an implicit endpoint is chosen by the runtime resolver (key, region,
    # per-model protocol and profile environment), never by the provider registry alone.
    return ((not selected.get("model") or actual["model"] == selected["model"])
            and (selected["provider"] == "auto" or actual["provider"] == selected["provider"])
            and all(not selected.get(k) or selected[k] == actual[k] for k in ("base_url", "api_mode")))


def _fallback_active(agent):
    return any(getattr(agent, key, False) is True for key in
               ("_pre_agent_fallback", "_provider_fallback_active", "_fallback_activated"))


def check_agent(agent, selected, config):
    """Restore the previous turn's primary first. A cooldown can keep its backup active."""
    if getattr(agent, "_fallback_activated", False) is True:
        agent._restore_primary_runtime()
    primary = getattr(agent, "_primary_runtime", None)
    if _fallback_active(agent) and isinstance(primary, dict) and not getattr(agent, "_pre_agent_fallback", False):
        return _matches(selected, route_values(primary.get("model"), primary, config))
    return _matches(selected, executed_route(agent, config))


def _verified_primary(selected, primary):
    return (isinstance(primary, dict)
            and all(key in primary for key in ("model", "provider", "base_url", "api_mode"))
            and _matches(selected, primary))


def acquisition_failure(agent, resolved_model, resolved_runtime, *, override=None, fallback_primary=None):
    claim = active_claim.get()
    if claim is None or claim.expected is None:
        return None
    config = claim.policy.effective(secrets=False, profile=claim.profile)[0]
    resolved = route_values(resolved_model, resolved_runtime, config)
    # [CN-fork] P-209: authenticate the resolver against the selection, then the acquired
    # agent against that concrete runtime (or the admission's explicit one-turn replacement).
    primary = resolved
    if getattr(agent, "_pre_agent_fallback", False) is True:
        primary = getattr(agent, "_pre_agent_primary_route", None)
    elif override is not None and fallback_primary is not None:
        primary = fallback_primary
    target = resolved if override is None else route_values(override["model"], override["runtime"], config)
    if not _verified_primary(claim.route, primary) or not check_agent(agent, target, config):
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
    if request.get("expected_route_v1") is not None:
        if getattr(agent, "_pre_agent_fallback", False) is True:
            valid = _verified_primary(selected, getattr(agent, "_pre_agent_primary_route", None))
        else:
            valid = check_agent(agent, selected, config)
        if not valid:
            return mismatch_result(selected, request["expected_route_v1"])
    result = run()
    result.update(execution(agent, selected, config))
    return result
