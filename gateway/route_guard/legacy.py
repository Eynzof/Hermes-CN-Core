"""[CN-fork] P-209: recover the old composer's pick only with evidence from its own profile."""
import asyncio
import logging

from gateway.route_guard.snapshot import conflict_for, deferred_pick, legacy_candidate
from gateway.route_guard.view import endpoint, route_values
from gateway.session_persistence import authority_persistence
from gateway.session_policy import entry_serves, policy_for_source
from gateway.session_route_identity import _named_entry
from persistence.core.errors import MUTATION_GUARD_REFUSALS, AuthorityRefusal

logger = logging.getLogger(__name__)


def _candidate(authority, sid, live):
    store = authority_persistence(authority)
    policy = policy_for_source(authority.runner, live.source)
    if policy is None or not policy.follows_profile:
        return None
    row = store.sessions.get(sid)
    if not row or not row.model_config.get("composer_override_profile"):
        return None
    profile = policy.read_profile(authority)
    candidate = legacy_candidate(policy, row, store, profile, deferred_pick(store, sid))
    return (candidate, row, profile) if candidate else None


def validated_target(candidate, profile):
    from hermes_cli.providers import get_provider

    model = candidate.get("model")
    if (not isinstance(model, str) or not model or model.lower() == "reset" or not candidate.get("provider")
            or not all(v is None or isinstance(v, str) for v in candidate.values())):
        raise AuthorityRefusal("legacy_pick_unverified")
    values = route_values(model, candidate, profile)
    provider = values["provider"]
    if provider in {"auto", "custom"}:
        raise AuthorityRefusal("unroutable_provider")
    entry = _named_entry(provider, profile)
    if provider.startswith("custom:") and not entry:
        raise AuthorityRefusal("unroutable_provider")
    if not entry and not get_provider(provider, allow_network=False):
        raise AuthorityRefusal("unroutable_provider")
    if (not entry_serves(candidate, profile) or (entry and (
            not candidate.get("base_url") or endpoint(entry.get("base_url")) != values["base_url"]))):
        raise AuthorityRefusal("endpoint_changed")
    return values


async def reconcile_legacy_bot_chat_pick(authority, ref, live):
    """The caller holds the mutation lock. A queued head must not block its own repair."""
    from gateway.session_authorities import async_owner_scope
    async with async_owner_scope(authority):
        await _reconcile(authority, ref, live)


async def _reconcile(authority, ref, live):
    from gateway.session_mutations import write_mutation
    sid = ref.session_id
    evidence = await asyncio.to_thread(_candidate, authority, sid, live)
    if not evidence:
        return
    candidate, row, profile = evidence
    try:
        target = validated_target(candidate, profile)
        params = {"session_id": sid, "request_id": f"legacy-pick:{sid}", "operation": "model",
                  "payload": {"model": target["model"], "provider": target["provider"]},
                  "expected_revision": row.runtime_revision, "expected_generation": row.runtime_generation}
        result = await write_mutation(authority, ref, params, None, principal_id="gateway:legacy-pick",
                                      legacy_target=target)
        if result.get("status") != "confirmation_required":
            live.route_conflict = None
            return
        reason = "confirmation_required"
    except MUTATION_GUARD_REFUSALS:
        return
    except AuthorityRefusal as exc:
        if exc.reason in {"session_busy", "stale_generation", "revision_conflict", "unknown_execution"}:
            return
        reason = exc.reason
    except Exception:  # health: allow BLE001 -- an unavailable switch probe must not wedge the FIFO
        logger.warning("Legacy pick on %s could not be verified", sid, exc_info=True)
        reason = "model_resolution_failed"
    live.route_conflict = conflict_for(candidate, reason)
