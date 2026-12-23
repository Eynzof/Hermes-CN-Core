"""[CN-fork] P-142, P-144, P-145: a Group Chat keeps answering after it changes hands.

A room that changed hands (WA-19 import from the standalone backend, a RoomLink hand-off) keeps the
events its earlier authority wrote at that authority's epoch. Before P-142 every later message in such a
thread failed policy replay with ``message.member authority epoch does not match the room``, and because
the policy snapshot holds only the room's oldest open discussion, the whole room stopped answering
(1.0.4-qa.1 GRP-12). P-144 closes a discussion that still cannot be planned instead of stalling the room;
P-145 re-runs the turn the fenced standalone process was still running when the room was imported.
"""

from __future__ import annotations

import sqlite3
import threading
from types import SimpleNamespace

import pytest

from gateway import hosted_room_discussion as discussion
from gateway import hosted_room_driver, hosted_rooms
from gateway.hosted_room_policy_checkpoint import HostedRoomPolicyCheckpoint
from gateway.hosted_rooms_gateway_import import import_standalone_rooms
from persistence_assembly import open_persistence, profile_scope
from tests.waiting import wait_until
from tui_gateway.hosted_room_service import UNREADABLE_DISCUSSION_REASON, HostedRoomService

MEMBERS = [{"member_id": "default", "profile": "default", "handle": "hermes"},
           {"member_id": "ops", "profile": "ops", "handle": "ops"}]


@pytest.fixture(name="store")
def store_fixture(tmp_path):
    handle = open_persistence(profile_scope(home=tmp_path))
    yield handle
    handle.close()


class _RPC:
    def __init__(self) -> None:
        self.sessions, self.submits = {}, []

    def resolve_exact(self, *, profile, title, source):
        return self.sessions.get((profile, title))

    def create(self, *, profile, title, source):
        self.sessions[(profile, title)] = session = {"session_id": f"{profile}-session", "title": title}
        return session

    def resume(self, *, profile, session_id, source):
        return {"session_id": session_id}

    def submit(self, **kwargs):
        self.submits.append(kwargs["profile"])
        kwargs["on_terminal"]({"status": "settled", "text": f"reply {len(self.submits)} from {kwargs['profile']}"})
        return {"accepted": True}

    def history(self, **kwargs):
        return []

    def info(self, **kwargs):
        return {"active": False, "task_id": None}


def _service(store, placement: str = "profile") -> tuple[HostedRoomService, _RPC]:
    service = HostedRoomService(
        SimpleNamespace(_methods={}, _sessions={}, _sessions_lock=threading.Lock()), store=store, placement=placement)
    service.rpc = service.runtime.rpc = rpc = _RPC()
    service.local_profiles = lambda: ("default", "ops")
    service.runtime.poll_interval_seconds = 0.02
    return service, rpc


def _events(store, room_id: str, placement: str = "profile") -> list[dict]:
    return hosted_rooms.read_events(store, placement=placement, room_id=room_id, since_seq=0)["events"]


def _kinds(store, room_id: str, placement: str = "profile") -> list[str]:
    return [event["kind"] for event in _events(store, room_id, placement)]


def _replies(store, room_id: str, placement: str = "profile") -> int:
    return _kinds(store, room_id, placement).count("message.member")


def _answer(service, store, room_id: str, *, replies: int, placement: str = "profile") -> None:
    service.start()
    try:
        wait_until(lambda: _replies(store, room_id, placement) >= replies, timeout=10, what="member reply")
    finally:
        assert service.stop(timeout=5.0)


def _gateway_store(tmp_path) -> None:
    with sqlite3.connect(tmp_path / "state.db") as conn:  # the gateway's SessionDB table the owner claim lives in
        conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)")


def _plan(store, room_id: str, *, strip_history: bool = False):
    room = hosted_rooms.room_state(store, placement="profile", room_id=room_id)
    snapshot = HostedRoomPolicyCheckpoint(store, placement="profile").snapshot(
        room_id=room_id, latest_seq=int(room["latest_seq"]))
    events = [{k: v for k, v in e.items() if k != "_historical_authority"} if strip_history else e
              for e in snapshot.events]
    return discussion.plan_next_task(
        room, events, local_profiles={m["profile"] for m in room["members"]},
        initial_watermarks=snapshot.watermarks, freeze_input_context=True)


# -- P-142: replying in a thread an earlier authority wrote ------------------------------------------------


def test_after_the_gateway_imports_a_room_a_reply_in_an_old_thread_is_answered(tmp_path, store):
    """WA-19: the thread was answered by the standalone backend (epoch 1); the gateway owns the room at epoch 3."""
    standalone, _ = _service(store, "shared")
    standalone.create_room(room_id="room-desk", name="Desk", members=MEMBERS)
    standalone.send(room_id="room-desk", event_id="user-1", payload={"text": "@ops first", "thread_id": "t-old"})
    _answer(standalone, store, "room-desk", replies=1, placement="shared")

    _gateway_store(tmp_path)
    assert import_standalone_rooms(tmp_path / "state.db") == 1
    room = hosted_rooms.room_state(store, placement="profile", room_id="room-desk")
    assert room["authority_epoch"] == 3

    gateway, rpc = _service(store)
    gateway.send(room_id="room-desk", event_id="user-2", payload={"text": "@ops again", "thread_id": "t-old"})
    _answer(gateway, store, "room-desk", replies=2)
    assert rpc.submits == ["ops"]
    assert "member.unavailable" not in _kinds(store, "room-desk")
    assert gateway.status("room-desk")["last_error"] is None


def test_after_a_roomlink_hand_off_the_old_thread_is_checked_against_the_gateway_that_wrote_it(store):
    """RoomLink: epoch 1 was written by another gateway. Its gateway-authored history is checked against
    that gateway, named from the room's committed transfers, never against the current one."""
    service, _ = _service(store)
    service.create_room(room_id="room-1", name="Room", members=MEMBERS)
    service.send(room_id="room-1", event_id="user-1", payload={"text": "@ops first", "thread_id": "t-old"})
    _answer(service, store, "room-1", replies=1)
    before = hosted_rooms.room_state(store, placement="profile", room_id="room-1")
    hosted_rooms.claim_authority(
        store, placement="profile", room_id="room-1", expected_gateway_id=before["authority_gateway_id"],
        expected_epoch=1, new_gateway_id="install:peer", event_id="claim-peer")
    hosted_rooms.append_event(
        store, placement="profile", room_id="room-1", event_id="user-2", kind="message.user",
        actor={"kind": "user", "id": "desktop"}, payload={"text": "@ops again", "thread_id": "t-old"},
        authority_gateway_id="install:peer", authority_epoch=2)

    decision = _plan(store, "room-1")
    assert (decision.status, decision.reason) == ("task", "member_turn")
    # Without the history the old settlement names a gateway that does not hold the room: still refused.
    with pytest.raises(discussion.DiscussionValidationError, match="requires a gateway actor"):
        _plan(store, "room-1", strip_history=True)


def test_an_event_newer_than_the_room_is_still_refused():
    room = {"room_id": "room-1", "name": "Room", "members": MEMBERS, "authority_gateway_id": "install:a",
            "authority_epoch": 2, "disbanded_at": None}
    base = {"room_id": "room-1", "actor": {"kind": "gateway", "id": "install:a"}, "created_at": 1.0}
    user = {**base, "seq": 1, "event_id": "user-1", "kind": "message.user", "actor": {"kind": "user", "id": "desktop"},
            "authority_epoch": 2, "payload": {"text": "@ops hi", "thread_id": "t"}}
    activity = {**base, "seq": 2, "event_id": "activity-1", "kind": "room.activity",
                "payload": {"status": "settled", "reason_code": "silent_round", "thread_id": "t",
                            "discussion_event_id": "user-1"}}
    for epoch, writer in ((3, None), (0, None), ("1", None), (1, {"authority_epoch": 1, "gateway_id": ""})):
        event = {**activity, "authority_epoch": epoch, **({"_historical_authority": writer} if writer else {})}
        with pytest.raises(discussion.DiscussionValidationError, match="authority epoch does not match"):
            discussion.plan_next_task(room, [user, event], local_profiles={"default", "ops"})
    # An older epoch with no proven history is checked against the current gateway.
    older = {**activity, "authority_epoch": 1}
    assert discussion.plan_next_task(room, [user, older], local_profiles={"default", "ops"}).status == "idle"


# -- P-144: one discussion that cannot be planned does not stall the room --------------------------------------


def test_a_discussion_whose_history_cannot_be_planned_is_closed_and_the_room_goes_on(tmp_path, store):
    service, _ = _service(store)
    service.create_room(room_id="room-1", name="Room", members=MEMBERS)
    service.send(room_id="room-1", event_id="user-1", payload={"text": "@ops first", "thread_id": "t-bad"})
    _answer(service, store, "room-1", replies=1)
    # A settlement no authority of this room could have written: refused on every replay.
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("UPDATE hosted_room_events SET authority_epoch=9 WHERE room_id='room-1' AND kind='turn.settled'")

    service.send(room_id="room-1", event_id="user-2", payload={"text": "@ops again", "thread_id": "t-bad"})
    service.send(room_id="room-1", event_id="user-3", payload={"text": "@ops new", "thread_id": "t-new"})
    _answer(service, store, "room-1", replies=2)

    events = _events(store, "room-1")
    [closed] = [e for e in events if e["kind"] == "room.activity"
                and e["payload"]["reason_code"] == UNREADABLE_DISCUSSION_REASON]
    assert (closed["payload"]["status"], closed["payload"]["thread_id"]) == ("settled", "t-bad")
    [user2] = [e for e in events if e["kind"] == "message.user" and e["payload"]["text"] == "@ops again"]
    assert closed["payload"]["discussion_event_id"] == user2["event_id"]
    assert [e["payload"]["thread_id"] for e in events if e["kind"] == "message.member"] == ["t-bad", "t-new"]
    assert "member.unavailable" not in _kinds(store, "room-1")
    assert not [a for a in service.status("room-1")["pending_actions"] if a["task_id"].startswith("prepare:")]


# -- P-145: a turn in flight when the room was imported ------------------------------------------------------


class _SideEffects:
    """Counts each time a member turn actually ran its (side-effecting) tool, across both processes."""

    def __init__(self) -> None:
        self.runs: list[str] = []


class _HangingRPC(_RPC):
    """The standalone member: it runs the tool at submit, then keeps answering until interrupted."""

    def __init__(self, effects: _SideEffects) -> None:
        super().__init__()
        self.effects, self.interrupts = effects, []

    def submit(self, **kwargs):
        self.effects.runs.append("standalone")
        self.submits.append(kwargs["profile"])
        return {"accepted": True}

    def info(self, **kwargs):
        return {"active": not self.interrupts, "task_id": None}

    def interrupt(self, **kwargs):
        self.interrupts.append(kwargs["expected_task_id"])
        return {"interrupted": True}


class _CountingRPC(_RPC):
    def __init__(self, effects: _SideEffects) -> None:
        super().__init__()
        self.effects = effects

    def submit(self, **kwargs):
        self.effects.runs.append("gateway")
        return super().submit(**kwargs)


def _fence_standalone_task(tmp_path, room_id: str, status: str) -> None:
    """What the standalone driver leaves when the import fences the room mid-turn."""
    with sqlite3.connect(tmp_path / "shared-state.db") as conn:
        conn.execute(
            """UPDATE hosted_room_driver_tasks SET status=?, run_gateway_id='install:standalone',
                   run_process_generation=1, run_lease_generation=1, started_at=1.0,
                   execution_generation=execution_generation+1,
                   cancel_id=CASE WHEN ?='stopping' THEN 'cancel-1' ELSE cancel_id END,
                   cancel_generation=CASE WHEN ?='stopping' THEN cancel_generation+1 ELSE cancel_generation END
               WHERE room_id=?""", (status, status, status, room_id))


def _pending_retries(service, room_id: str) -> list[dict]:
    return [a for a in service.status(room_id)["pending_actions"]
            if a["kind"] == "retry" and not a["task_id"].startswith("prepare:")]


def test_a_turn_the_member_was_running_at_the_import_runs_its_tools_once_and_waits_for_the_user(tmp_path, store):
    """The fence stops only the old reply: the member's tools may already have acted. The gateway never
    re-runs that turn by itself; the standalone run is interrupted; only the user's Retry runs it again."""
    effects = _SideEffects()
    standalone, _ = _service(store, "shared")
    standalone.rpc = standalone.runtime.rpc = old = _HangingRPC(effects)
    standalone.runtime.lease_ttl_seconds = 0.4
    standalone.create_room(room_id="room-desk", name="Desk", members=MEMBERS)
    standalone.send(room_id="room-desk", event_id="user-1", payload={"text": "@ops send the report", "thread_id": "t"})
    standalone.start()
    try:
        wait_until(lambda: effects.runs == ["standalone"], timeout=5, what="the standalone turn running")
        _gateway_store(tmp_path)
        assert import_standalone_rooms(tmp_path / "state.db") == 1
        wait_until(lambda: old.interrupts, timeout=5, what="the standalone turn interrupted")
    finally:
        assert standalone.stop(timeout=5.0)

    [task] = hosted_room_driver.list_tasks(store, placement="profile", room_id="room-desk")
    assert task["status"] == "deferred" and task["result"]["reason"] == "handoff_interrupted"

    gateway, _ = _service(store)
    gateway.rpc = gateway.runtime.rpc = _CountingRPC(effects)
    gateway.start()
    try:
        wait_until(lambda: "turn.deferred" in _kinds(store, "room-desk"), timeout=5, what="the uncertain turn shown")
        wait_until(lambda: gateway.runtime.status()["cycles"] > 20, timeout=5, what="more driver passes")
        # Shown at once as a turn whose outcome is unknown, and not run again.
        assert effects.runs == ["standalone"]
        [retry] = _pending_retries(gateway, "room-desk")
        assert gateway.status("room-desk")["blocked"] is False
        # The room goes on with later messages meanwhile.
        gateway.send(room_id="room-desk", event_id="user-2", payload={"text": "@ops next", "thread_id": "t-2"})
        wait_until(lambda: _replies(store, "room-desk") == 1, timeout=5, what="a later message answered")
        assert effects.runs == ["standalone", "gateway"]
        # Only the user's Retry runs the uncertain turn again.
        gateway.retry_room_task("room-desk", task_id=retry["task_id"], member_id=retry["member_id"],
                                execution_generation=retry["execution_generation"])
        wait_until(lambda: _replies(store, "room-desk") == 2, timeout=5, what="the retried turn answered")
    finally:
        assert gateway.stop(timeout=5.0)
    assert effects.runs == ["standalone", "gateway", "gateway"]
    [deferred] = [e for e in _events(store, "room-desk") if e["kind"] == "turn.deferred"]
    assert deferred["payload"]["reason"] == "handoff_interrupted"


@pytest.mark.parametrize("status", ["running", "indeterminate"])
def test_an_uncertain_turn_copied_by_the_import_is_never_rerun_automatically(tmp_path, store, status):
    standalone, _ = _service(store, "shared")
    standalone.create_room(room_id="room-desk", name="Desk", members=MEMBERS)
    standalone.send(room_id="room-desk", event_id="user-1", payload={"text": "@ops hi", "thread_id": "t"})
    _fence_standalone_task(tmp_path, "room-desk", status)

    _gateway_store(tmp_path)
    assert import_standalone_rooms(tmp_path / "state.db") == 1
    [task] = hosted_room_driver.list_tasks(store, placement="profile", room_id="room-desk")
    assert task["status"] == "deferred"

    gateway, rpc = _service(store)
    gateway.start()
    try:
        wait_until(lambda: "turn.deferred" in _kinds(store, "room-desk"), timeout=5, what="the uncertain turn shown")
        wait_until(lambda: gateway.runtime.status()["cycles"] > 20, timeout=5, what="more driver passes")
    finally:
        assert gateway.stop(timeout=5.0)
    assert rpc.submits == [] and _replies(store, "room-desk") == 0
    assert len(_pending_retries(gateway, "room-desk")) == 1


def test_a_turn_not_yet_given_to_the_member_is_answered_after_the_import(tmp_path, store):
    standalone, _ = _service(store, "shared")
    standalone.create_room(room_id="room-desk", name="Desk", members=MEMBERS)
    standalone.send(room_id="room-desk", event_id="user-1", payload={"text": "@ops hi", "thread_id": "t"})
    [queued] = hosted_room_driver.list_tasks(store, placement="shared", room_id="room-desk")
    assert queued["status"] == "queued"

    _gateway_store(tmp_path)
    assert import_standalone_rooms(tmp_path / "state.db") == 1
    gateway, rpc = _service(store)
    _answer(gateway, store, "room-desk", replies=1)
    assert rpc.submits == ["ops"]
    assert "turn.deferred" not in _kinds(store, "room-desk")


def test_a_turn_the_user_was_stopping_when_the_room_was_imported_is_cancelled_not_rerun(tmp_path, store):
    standalone, _ = _service(store, "shared")
    standalone.create_room(room_id="room-desk", name="Desk", members=MEMBERS)
    standalone.send(room_id="room-desk", event_id="user-1", payload={"text": "@ops hi", "thread_id": "t"})
    _fence_standalone_task(tmp_path, "room-desk", "stopping")

    _gateway_store(tmp_path)
    assert import_standalone_rooms(tmp_path / "state.db") == 1
    [task] = hosted_room_driver.list_tasks(store, placement="profile", room_id="room-desk")
    assert task["status"] == "cancelled"
