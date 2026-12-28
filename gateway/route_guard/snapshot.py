"""[CN-fork] P-209: bind the route resolver to the policy's owner, including read-only REST."""
from __future__ import annotations

import json

from gateway.route_guard.view import fields, resolve_effective_session_route, route_token, route_values
from gateway.session_persistence import authority_persistence
from gateway.session_policy import policy_for_source, restore_policy
from persistence.core.errors import AuthorityRefusal


def deferred_pick(store, sid):
    stored = store.runtime.deferred_pick(sid)
    return stored.pick if stored is not None and "application_id" in stored.pick else None


def legacy_candidate(policy, row, store, profile, pending):
    from gateway.session_local_migration import composer_pick_holds
    if not policy.follows_profile or not profile or pending or row is None:
        return None
    data = row.model_config
    if not data.get("composer_override_profile") or not composer_pick_holds(row, profile):
        return None
    if (json.loads(policy.config_json).get("model") or {}).get("selection_profile") is not None:
        return None
    if "model" in store.runtime.policy_picks(row.session_id):
        return None
    return {k: data.get(k) for k in ("model", "provider", "base_url", "api_mode")}


def conflict_for(candidate, reason):
    return {"dropped_model": str(candidate.get("model") or ""),
            "dropped_provider": str(candidate.get("provider") or ""), "reason": reason}


def _welcome_model(policy, profile):
    if policy.ignore_user_config or json.loads(policy.request_json).get("model"):
        return None
    block = (profile or {}).get("model") or {}
    provider = block.get("provider") if policy.follows_profile and profile is not None else policy.provider
    if str(provider or "").strip().lower() not in {"", "auto"}:
        return None
    from hermes_cli.anon_auth import GUEST_MODEL, free_tier_route
    return GUEST_MODEL if free_tier_route() else None


def from_store(store, sid, policy, profile, *, conflict=None, deferred=...):
    row = store.sessions.get(sid)
    if row is None:
        raise AuthorityRefusal("not_found")
    pending = deferred_pick(store, sid) if deferred is ... else deferred
    candidate = legacy_candidate(policy, row, store, profile, pending)
    if candidate is not None:
        conflict = conflict or conflict_for(candidate, "legacy_pick_unverified")
    else:
        conflict = None
    # [CN-fork] P-209: a frozen session can explicitly select a provider added after creation.
    # The live catalog applies only to the queued target, never to the active selection.
    pending_profile = None
    if pending and "preview" not in pending and not policy.followed_sections and not policy.ignore_user_config:
        from gateway.session_policy import read_owned_profile
        pending_profile = read_owned_profile(store.scope.profile_dir)
    return resolve_effective_session_route(
        sid, policy, profile, row.runtime_generation, deferred=pending, pending_profile=pending_profile, conflict=conflict,
        picked=not policy.follows_profile and "model" in store.runtime.policy_picks(sid),
        default_model=_welcome_model(policy, profile))


def snapshot(authority, ref, *, profile=..., policy=None, deferred=...):
    from gateway.session_authorities import owner_scope
    live = authority.sessions.get(ref.session_id)
    if live is None:
        return None
    policy = policy or policy_for_source(authority.runner, live.source)
    if policy is None:
        return None
    with owner_scope(authority):
        if profile is ...:
            profile = policy.read_profile(authority)
        return from_store(authority_persistence(authority), ref.session_id, policy, profile, deferred=deferred,
                          conflict=getattr(live, "route_conflict", None))


def pending_fields(authority, ref, generation, selected):
    """Project the queue event at its handle's fence. Producer-only cron routes are
    immutable and have no picks. They need neither a second row read nor a receipt scan."""
    if selected is not None:
        return fields(dict(selected, revision=generation))
    live = authority.sessions[ref.session_id]
    policy = policy_for_source(authority.runner, live.source)
    if policy is None:
        return {}
    if policy.source == "cron":
        return fields(resolve_effective_session_route(ref.session_id, policy, None, generation))
    return fields(snapshot(authority, ref, policy=policy))


def stored_fields(store, sid):
    """Read the logical owner's policy even when a compressed physical row was requested."""
    from gateway.session_policy import read_owned_profile
    from gateway.run import _profile_runtime_scope

    owner = store.bindings.lineage_owner(sid)
    if not store.bindings.binding_marks(owner).policy:
        row = store.sessions.get(sid)
        if row is None:
            return {}
        # Pre-policy rows still use the endpoint catalog from their own home. There
        # is no authority over their model yet, so they use revision zero.
        block = row.model_config or {}
        profile = {}
        if block:
            home = store.scope.profile_dir
            with _profile_runtime_scope(home):
                profile = read_owned_profile(home) or {}
        values = route_values(row.model or block.get("model"), block, profile)
        return fields(dict(values, source="frozen", revision=0, token=route_token(sid, values)))
    policy = restore_policy(store.bindings.receipt(owner).policy)
    home = store.scope.profile_dir
    with _profile_runtime_scope(home):
        profile = read_owned_profile(home) if policy.follows_profile else None
        return fields(from_store(store, owner, policy, profile))


def creation_route(policy):
    config = json.loads(policy.get("config_json") or "{}")
    return route_values(policy.get("model"), config.get("model") or {}, config)
