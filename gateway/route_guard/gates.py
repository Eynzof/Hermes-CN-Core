"""[CN-fork] P-209: check before admitting, claiming and modifying history."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from gateway.route_guard.snapshot import snapshot
from gateway.route_guard.view import RouteView, fields
from gateway.session_persistence import authority_persistence
from gateway.session_policy import LocalSessionPolicy, _TURN_PROFILE, policy_for_source
from persistence.core.errors import AuthorityRefusal


class RouteMismatch(AuthorityRefusal):
    wire_code = 4009
    admitted = False

    def __init__(self, expected, route):
        super().__init__("route_mismatch")
        actual = route or {}
        self.route_data = {"expected_route": expected, "route": route,
                           **{f"actual_{key}": actual.get(key) for key in
                              ("model", "provider", "source", "token", "revision")}}


def check(expected, route):
    if expected is not None and (not route or expected != (route.get("pending") or route)["token"]):
        raise RouteMismatch(expected, route)


def admission_gate(authority, request, gate):
    """Resolve outside SQLite. Only *new* admissions run this gate, after duplicate/digest checks."""
    expected = request.payload.get("expected_route")
    if expected is None or gate is not None:
        return gate
    route = snapshot(authority, request.ref)

    def verify():
        check(expected, route)

    return verify


def publish_selection(authority, ref, route):
    live = authority.sessions.get(ref.session_id)
    if live is not None and route:
        live.event_stream.publish(ref.session_id, fields(route), event_type="session.info")


async def check_rewind(authority, ref, expected, principal_id, request_id):
    store = authority_persistence(authority)
    if expected is None or await asyncio.to_thread(store.runtime.has_mutation_receipt, principal_id,
                                                   ref.session_id, request_id):
        return
    route = await asyncio.to_thread(snapshot, authority, ref)
    try:
        check(expected, route)
    except RouteMismatch:
        publish_selection(authority, ref, route)
        raise


@dataclass(frozen=True)
class Claim:
    sid: str
    policy: LocalSessionPolicy
    profile: dict | None
    route: RouteView
    expected: str | None


active_claim: ContextVar[Claim | None] = ContextVar("route_guard_claim", default=None)


def read_claim(authority, ref, live, first):
    policy = policy_for_source(authority.runner, live.source)
    if policy is None:
        return None
    from gateway.session_authorities import owner_scope
    with owner_scope(authority):
        profile = policy.read_profile(authority, for_turn=True)
        route = snapshot(authority, ref, profile=profile, policy=policy)
    return Claim(ref.session_id, policy, profile, route, first["payload"].get("expected_route"))


@contextmanager
def claim_scope(claim):
    """Carry the exact profile read into the executor. Never serialize a hydrated profile into an admission."""
    if claim is None:
        yield
        return
    current = active_claim.set(claim)
    held = _TURN_PROFILE.set((claim.policy, claim.profile))
    try:
        yield
    finally:
        _TURN_PROFILE.reset(held)
        active_claim.reset(current)


def mismatch_result(route, expected):
    return {"status": "failed", "failed": True, "completed": False, "api_calls": 0, "messages": [],
            "final_response": "", "error": "route_mismatch", "reason_code": "route_mismatch",
            "reason": "route_mismatch", "code": 4009, "route": route, "expected_route": expected}


def publish_failure(live, sid, row, result):
    payload = {key: result[key] for key in ("reason", "reason_code", "code", "route", "expected_route")}
    payload.update(admission_id=row["admission_id"], submission_id=row["request_id"], status="failed",
                   message="route_mismatch")
    live.event_stream.publish(sid, payload, event_type="error")


async def fail_queued(authority, ref, live, row, claim):
    from gateway.session_ingress_media import release_admission_media
    from gateway.session_runtime_workers import tracked_write

    aid = row["admission_id"]
    store = authority_persistence(authority)
    result = mismatch_result(claim.route if claim else None, row["payload"]["expected_route"])

    def write():
        return store.admissions.cancel(epoch=authority.epoch, admission_id=aid,
                                       failure_result={"result": result, "usage": {}})

    async def publish(saved):
        if saved.outcome != "failed":
            return
        authority._publish_pending(ref, selected_route=result['route'])
        publish_failure(live, ref.session_id, row, result)
        waiter = authority.waiters.pop(aid, None)
        if waiter is not None and not waiter.done():
            waiter.set_exception(RouteMismatch(result["expected_route"], result["route"]))
        await asyncio.to_thread(release_admission_media, store, aid)

    await tracked_write(authority, write, then=publish)
