"""FIFO admission queue, awaiting-human slot release and cancel paths for async delegation (Stage 3 / M6a).

At capacity a background unit enters a bounded FIFO queue (durable ``state='queued'``) and starts
when a slot frees; a unit paused on a human escalation releases its slot; stop / session end cancel
queued units instead of stranding them; a dead owner's queued row is recovered as "never started".
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from tests.waiting import wait_until
from tools import async_delegation as ad
from tools.process_registry import process_registry


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ad._reset_for_tests()
    _drain_queue()
    yield
    ad.interrupt_all(reason="test teardown")
    with contextlib.suppress(AssertionError):
        wait_until(lambda: ad.active_count() == 0, timeout=5, what="delegations drained")
    ad._reset_for_tests()
    _drain_queue()


def _drain_queue() -> list:
    out = []
    while not process_registry.completion_queue.empty():
        try:
            out.append(process_registry.completion_queue.get_nowait())
        except Exception:
            break
    return out


def _events_by_id(events) -> dict:
    return {e.get("delegation_id"): e for e in events if isinstance(e, dict)}


def _runner(gate: threading.Event, started: threading.Event | None = None, summary: str = "done"):
    def runner():
        if started is not None:
            started.set()
        gate.wait(timeout=30)
        return {"status": "completed", "summary": summary}
    return runner


def _dispatch(goal, runner, *, max_children=1, max_queued=2, interrupt_fn=None, session_key=""):
    return ad.dispatch_async_delegation(
        goal=goal, context=None, toolsets=None, role="leaf", model="m", session_key=session_key,
        runner=runner, interrupt_fn=interrupt_fn, max_async_children=max_children,
        max_queued_children=max_queued)


def _status(delegation_id: str) -> str | None:
    for record in ad.list_async_delegations():
        if record.get("delegation_id") == delegation_id:
            return record.get("status")
    return None


def test_fifo_queue_starts_the_oldest_unit_when_a_slot_frees():
    gates = [threading.Event() for _ in range(3)]
    started = [threading.Event() for _ in range(3)]
    first = _dispatch("one", _runner(gates[0], started[0]), interrupt_fn=gates[0].set)
    assert first["status"] == "dispatched" and not first.get("queued")
    wait_until(started[0].is_set, what="first unit started")

    second = _dispatch("two", _runner(gates[1], started[1]), interrupt_fn=gates[1].set)
    third = _dispatch("three", _runner(gates[2], started[2]), interrupt_fn=gates[2].set)
    assert second.get("queued") is True and third.get("queued") is True
    assert _status(first["delegation_id"]) == "running"
    assert _status(second["delegation_id"]) == "queued"
    assert _status(third["delegation_id"]) == "queued"
    # The durable ledger records the queued state too (status surfaces and recovery read it).
    assert ad.get_durable_delegation(second["delegation_id"])["state"] == "queued"

    gates[0].set()
    wait_until(started[1].is_set, what="second unit dequeued")
    assert _status(second["delegation_id"]) == "running"
    assert _status(third["delegation_id"]) == "queued"
    assert ad.get_durable_delegation(second["delegation_id"])["state"] == "running"

    gates[1].set()
    wait_until(started[2].is_set, what="third unit dequeued")
    assert _status(third["delegation_id"]) == "running"
    gates[2].set()
    wait_until(lambda: ad.active_count() == 0, what="all units finished")
    events = _events_by_id(_drain_queue())
    ids = (first["delegation_id"], second["delegation_id"], third["delegation_id"])
    assert [events[d]["status"] for d in ids] == ["completed", "completed", "completed"]


def test_queue_is_bounded_and_rejects_when_full():
    gate = threading.Event()
    first = _dispatch("one", _runner(gate), max_queued=1, interrupt_fn=gate.set)
    wait_until(lambda: _status(first["delegation_id"]) == "running", what="first unit running")
    second = _dispatch("two", _runner(threading.Event()), max_queued=1)
    assert second.get("queued") is True

    third = _dispatch("three", _runner(threading.Event()), max_queued=1)
    assert third["status"] == "rejected"
    assert "capacity reached" in third["error"]
    assert "FIFO queue is full (1 queued)" in third["error"]
    # max_queued_children=0 keeps the old immediate rejection (no queue state at all).
    disabled = _dispatch("four", _runner(threading.Event()), max_queued=0)
    assert disabled["status"] == "rejected" and "FIFO queue" not in disabled["error"]


def test_awaiting_human_releases_the_slot_and_dequeues_the_next_unit():
    gate1, gate2 = threading.Event(), threading.Event()
    started2 = threading.Event()
    first = _dispatch("needs login", _runner(gate1), interrupt_fn=gate1.set)
    wait_until(lambda: _status(first["delegation_id"]) == "running", what="first unit running")
    second = _dispatch("queued work", _runner(gate2, started2), interrupt_fn=gate2.set)
    assert second.get("queued") is True

    assert ad.mark_awaiting_human(first["delegation_id"], reason="login") is True
    wait_until(started2.is_set, what="queued unit started once the human wait released the slot")
    assert _status(first["delegation_id"]) == "awaiting_human"
    assert _status(second["delegation_id"]) == "running"
    assert ad.get_durable_delegation(first["delegation_id"])["state"] == "awaiting_human"
    # Idempotent: a second mark on an already-paused unit is a no-op.
    assert ad.mark_awaiting_human(first["delegation_id"], reason="login") is True

    # The paused worker's late return still finalizes (awaiting_human is a finalizable state).
    gate1.set()
    wait_until(lambda: _status(first["delegation_id"]) == "completed", what="awaiting unit finalized")
    gate2.set()
    wait_until(lambda: ad.active_count() == 0, what="delegations drained")
    events = _events_by_id(_drain_queue())
    assert events[first["delegation_id"]]["status"] == "completed"
    assert events[second["delegation_id"]]["status"] == "completed"


def test_interrupt_all_cancels_queued_units_without_starting_them():
    gate, never, stop_seen = threading.Event(), threading.Event(), threading.Event()

    def _stop():
        stop_seen.set()
        gate.set()

    first = _dispatch("running", _runner(gate), interrupt_fn=_stop)
    wait_until(lambda: _status(first["delegation_id"]) == "running", what="first unit running")
    queued = _dispatch("queued", _runner(never))
    assert queued.get("queued") is True

    assert ad.interrupt_all(reason="/stop") >= 1
    wait_until(lambda: ad.active_count() == 0, what="stop drained every unit")
    events = _events_by_id(_drain_queue())
    queued_evt = events[queued["delegation_id"]]
    assert queued_evt["status"] == "interrupted"
    assert "still queued" in queued_evt["error"] and "/stop" in queued_evt["error"]
    assert stop_seen.is_set()  # the running unit was interrupted through its interrupt_fn
    assert first["delegation_id"] in events
    assert not never.is_set()  # the queued runner never started


def test_interrupt_for_session_cancels_its_own_queued_unit_only():
    gate, started_other = threading.Event(), threading.Event()
    first = _dispatch("running", _runner(gate), session_key="sess-a", interrupt_fn=gate.set)
    wait_until(lambda: _status(first["delegation_id"]) == "running", what="first unit running")
    own = _dispatch("own queued", _runner(threading.Event()), session_key="sess-a")
    other = _dispatch("other queued", _runner(threading.Event(), started_other), session_key="sess-b")
    assert own.get("queued") is True and other.get("queued") is True

    assert ad.interrupt_for_session(session_key="sess-a", reason="session_end") >= 1
    events = _events_by_id(_drain_queue())
    own_evt = events[own["delegation_id"]]
    assert own_evt["status"] == "interrupted" and "still queued" in own_evt["error"]
    # The other session's queued unit is untouched: it starts as soon as the cancelled unit frees its slot.
    wait_until(started_other.is_set, what="other session's queued unit dequeued")


def test_recovery_reports_a_dead_owners_queued_row_as_never_started(tmp_path):
    ad._persist_dispatch({"delegation_id": "deleg-queued", "session_key": "s", "origin_ui_session_id": "ui",
                          "parent_session_id": "p", "dispatched_at": time.time(), "status": "queued"})
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=30)
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute("UPDATE async_delegations SET owner_pid=?, owner_started_at=NULL WHERE delegation_id=?",
                     (dead.pid, "deleg-queued"))
        conn.commit()
    finally:
        conn.close()

    assert ad.recover_abandoned_delegations() == 1
    row = ad.get_durable_delegation("deleg-queued")
    assert (row["state"], row["delivery_state"]) == ("unknown", "pending")
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        event = json.loads(conn.execute(
            "SELECT event_json FROM async_delegations WHERE delegation_id=?", ("deleg-queued",)).fetchone()[0])
    finally:
        conn.close()
    assert "still queued" in event["error"] and "never started" in event["error"]
