"""[CN-fork] P-143: a member profile still starting does not fail the room's turn.

Right after the gateway (re)starts, hot-serve is still building a member's profile and the room session
lookup is refused with ``runtime_draining`` before anything was submitted. The turn goes back to the queue
with the route backoff, as a proven not-admitted submit does; any other refusal still fails it.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from gateway import hosted_room_driver as state
from gateway import hosted_rooms
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import open_persistence, profile_scope
from tests.tui_gateway.test_hosted_room_driver_runtime import (
    BINDING, PROFILE, ROOM_ID, FakeSessionRPC, _admit, _identity, _runtime,
)


@pytest.fixture(name="store")
def store_fixture(tmp_path):
    """A store handle on the test home, closed at teardown."""
    handle = open_persistence(profile_scope(home=tmp_path))
    yield handle
    handle.close()


@pytest.fixture
def db(tmp_path: Path, store) -> Path:
    path = tmp_path / "state.db"
    hosted_rooms.create_room(
        store, placement="profile",
        room_id=ROOM_ID,
        name="Release room",
        members=[{"profile": PROFILE, "handle": PROFILE}],
        authority_gateway_id=BINDING.gateway_id,
        now=time.time(),
    )
    return path


class DrainingThenReadyRPC(FakeSessionRPC):
    """[CN-fork] P-143: the member's profile is still starting, so the room session lookup is refused."""

    def __init__(self, refusals: int, reason: str = "runtime_draining") -> None:
        super().__init__()
        self.refusals, self.reason = refusals, reason
        self.submitted_generations: list[int] = []

    def resolve_exact(self, **kwargs):
        if self.refusals > 0:
            self.refusals -= 1
            raise AuthorityRefusal(self.reason, field="profile", detail="the profile is still starting")
        return super().resolve_exact(**kwargs)

    def submit(self, **kwargs):
        self.submitted_generations.append(kwargs["execution_generation"])
        return super().submit(**kwargs)


def test_a_member_profile_still_starting_requeues_the_turn_instead_of_failing_it(db: Path, store):
    now = [100.0]
    identity = _identity()
    _admit(store, identity, prompt="Answer once the profile is up.")
    rpc = DrainingThenReadyRPC(refusals=2)
    runtime = _runtime(store, rpc, clock=lambda: now[0], lease_ttl_seconds=30,
                       unavailable_retry_min_seconds=2, unavailable_retry_max_seconds=4)

    runtime._run_cycle()
    task = state.get_task(store, identity, placement="profile")
    assert task["status"] == "queued" and rpc.submitted_generations == []
    runtime._run_cycle()  # backing off
    assert state.get_task(store, identity, placement="profile")["status"] == "queued"
    now[0] += 2
    runtime._run_cycle()
    assert state.get_task(store, identity, placement="profile")["status"] == "queued"
    now[0] += 4
    runtime._run_cycle()
    task = state.get_task(store, identity, placement="profile")
    assert task["status"] == "settled"
    assert task["payload"]["prompt"] == "Answer once the profile is up."
    assert len(rpc.submitted_generations) == 1


def test_any_other_refusal_before_submit_still_fails_the_turn(db: Path, store):
    identity = _identity()
    _admit(store, identity)
    rpc = DrainingThenReadyRPC(refusals=1, reason="profile_mismatch")
    runtime = _runtime(store, rpc, clock=lambda: 100.0)
    runtime._run_cycle()
    assert state.get_task(store, identity, placement="profile")["status"] == "failed"
    assert rpc.submitted_generations == []


def test_a_profile_that_never_finishes_starting_fails_the_turn_after_the_wait_bound(db: Path, store):
    now = [100.0]
    identity = _identity()
    _admit(store, identity)
    rpc = DrainingThenReadyRPC(refusals=1000)
    runtime = _runtime(store, rpc, clock=lambda: now[0], lease_ttl_seconds=30,
                       unavailable_retry_min_seconds=2, unavailable_retry_max_seconds=4)
    runtime.profile_start_wait_seconds = 10

    for _ in range(3):  # refused at 0 s, 4 s and 8 s: still waiting for the profile
        runtime._run_cycle()
        assert state.get_task(store, identity, placement="profile")["status"] == "queued"
        now[0] += 4
    runtime._run_cycle()  # 12 s: past the bound
    task = state.get_task(store, identity, placement="profile")
    assert task["status"] == "failed" and task["result"]["error"] == "runtime_draining"
    assert rpc.submitted_generations == []
    assert "still starting after 10s" in runtime.status()["last_error"]

