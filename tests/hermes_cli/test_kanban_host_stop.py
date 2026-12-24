"""[CN-fork] P-148: an attempt the host stopped on purpose goes back to the queue uncounted.

Quitting the desktop app twice while a card ran used to block it (two "crashes"), and three cards
running at one quit were all blocked as a systemic failure. A crash or a SIGKILL still counts.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

import psutil
import pytest

from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_host_stop
from hermes_cli.turn_exit import turn_exit_code
from tests.waiting import wait_until


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


def _dead_pid() -> int:
    pid = 3_900_000
    while psutil.pid_exists(pid):
        pid += 1
    return pid


def _running(conn, title="card", *, owner_pid=None):
    """A claimed card whose worker is gone; ``owner_pid``: the gateway that admitted it."""
    tid = kb.create_task(conn, title=title, assignee="default")
    return tid, _claim(conn, tid, owner_pid=owner_pid)


def _claim(conn, tid, *, owner_pid=None):
    task = kb.claim_task(conn, tid)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (_dead_pid(), tid))
        if owner_pid is not None:
            kb._append_event(conn, tid, "owner_admitted", {"pid": owner_pid}, run_id=task.current_run_id)
    return task


def _params(task):
    return {"task_id": task.id, "run_id": task.current_run_id, "claim_lock": task.claim_lock}


def _state(conn, tid):
    row = conn.execute("SELECT status, consecutive_failures FROM tasks WHERE id=?", (tid,)).fetchone()
    return row["status"], row["consecutive_failures"]


def test_three_cards_stopped_at_once_twice_in_a_row_are_not_counted(conn, monkeypatch):
    # The receipt names no ledger here; whether the owner's ledger still holds the card is tested elsewhere.
    monkeypatch.setattr("hermes_cli.kanban_owner_recovery.owner_reclaim_blocked", lambda *_a, **_k: False)
    tids = [kb.create_task(conn, title=f"card {i}", assignee="default") for i in range(3)]
    for _quit in range(2):
        for tid in tids:
            _claim(conn, tid, owner_pid=4242)
        assert sorted(kanban_host_stop.record_owner_stop(4242)) == sorted(tids)
        assert kbd.detect_crashed_workers(conn) == []
        assert {_state(conn, tid) for tid in tids} == {("ready", 0)}
    runs = conn.execute("SELECT outcome, error FROM task_runs WHERE task_id=?", (tids[0],)).fetchall()
    assert [r["outcome"] for r in runs] == ["reclaimed", "reclaimed"] and "stopped by the host" in runs[0]["error"]


def test_a_gateway_marks_only_the_attempts_it_admitted(conn):
    mine, _ = _running(conn, "mine", owner_pid=os.getpid())
    _running(conn, "another gateway's", owner_pid=os.getpid() + 1)
    _running(conn, "never admitted")
    assert kanban_host_stop.record_owner_stop() == [mine]


def test_a_stop_says_nothing_about_a_later_attempt(conn):
    tid, first = _running(conn)
    assert kanban_host_stop.record_worker_stop(kb.kanban_db_path(), _params(first))
    kbd.detect_crashed_workers(conn)
    _claim(conn, tid)
    assert not kanban_host_stop.record_worker_stop(kb.kanban_db_path(), _params(first))  # no longer its card
    assert kbd.detect_crashed_workers(conn) == [tid]
    assert _state(conn, tid) == ("ready", 1)


def _bind(conn, task):
    """This process is the run's interpreter, as ``bind_worker_context`` records it."""
    with kb.write_txn(conn):
        kb._append_event(conn, task.id, "worker_bound", {"pid": os.getpid(), "claim_lock": task.claim_lock},
                         run_id=task.current_run_id)


def _end_turn(task, result):
    """The interpreter's own epilogue, for the turn result ``run_conversation`` returned."""
    context = {**_params(task), "db": str(kb.kanban_db_path())}
    session_kanban._record_worker_result(context, turn_exit_code(result, kanban_worker=True), "")


_INTERRUPTED = {"interrupted": True, "completed": False}


@pytest.fixture
def owner_settled(monkeypatch):
    """The receipts here name no ledger; whether the owner's ledger still holds a card is tested elsewhere."""
    monkeypatch.setattr("hermes_cli.kanban_owner_recovery.owner_reclaim_blocked", lambda *_a, **_k: False)
    monkeypatch.setattr(session_kanban, "_TURNS_DONE", threading.Event())


@pytest.mark.parametrize("client_stopped_too", [False, True])
def test_three_turns_the_stop_interrupted_are_not_counted(conn, owner_settled, client_stopped_too):
    """The interpreter outlives the gateway's Stop long enough to record 130, after ``host_stopped``."""
    tasks = [_running(conn, f"card {i}", owner_pid=4242)[1] for i in range(3)]
    for task in tasks:
        _bind(conn, task)
    assert len(kanban_host_stop.record_owner_stop(4242)) == 3
    for task in tasks:
        _end_turn(task, _INTERRUPTED)
        if client_stopped_too:  # quitting the app also ends the worker client, which writes its own event last
            assert kanban_host_stop.record_worker_stop(kb.kanban_db_path(), _params(task))
    assert kbd.detect_crashed_workers(conn) == []
    assert kbd.detect_crashed_workers._last_auto_blocked == []
    assert {_state(conn, task.id) for task in tasks} == {("ready", 0)}


def test_interrupted_turns_still_reach_the_stop_limit(conn, owner_settled):
    tid = kb.create_task(conn, title="card", assignee="default")
    for stops in range(1, kanban_host_stop.HOST_STOP_LIMIT + 1):
        task = _claim(conn, tid, owner_pid=4242)
        _bind(conn, task)
        kanban_host_stop.record_owner_stop(4242)
        _end_turn(task, _INTERRUPTED)
        kbd.detect_crashed_workers(conn)
        assert _state(conn, tid)[0] == ("blocked" if stops == kanban_host_stop.HOST_STOP_LIMIT else "ready")


@pytest.mark.parametrize(("result", "event", "failures"), [
    ({"failed": True}, "crashed", 1),
    (None, "crashed", 1),  # the turn raised
    ({"completed": True}, "protocol_violation", 0),  # finished, but never closed its card
    ({"failed": True, "failure_reason": "rate_limit"}, "rate_limited", 0),
])
def test_the_attempts_own_result_outranks_a_stop(conn, owner_settled, result, event, failures):
    tid, task = _running(conn, owner_pid=4242)
    _bind(conn, task)
    assert kanban_host_stop.record_owner_stop(4242) == [tid]
    _end_turn(task, result)
    kbd.detect_crashed_workers(conn)
    kinds = [row["kind"] for row in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (tid,))]
    assert event in kinds and "reclaimed" not in kinds
    assert _state(conn, tid) == ("ready", failures)


def test_a_card_completed_while_the_gateway_stops_stays_done(conn, owner_settled):
    tid, task = _running(conn, owner_pid=4242)
    _bind(conn, task)
    kanban_host_stop.record_owner_stop(4242)
    assert kb.complete_task(conn, tid, summary="done", expected_run_id=task.current_run_id)
    _end_turn(task, {"completed": True})
    assert kbd.detect_crashed_workers(conn) == []
    assert _state(conn, tid) == ("done", 0)


@pytest.mark.parametrize("stopped_later", [False, True])
def test_an_interruption_the_stop_did_not_cause_still_counts(conn, owner_settled, stopped_later):
    tid, task = _running(conn, owner_pid=4242)
    _bind(conn, task)
    _end_turn(task, _INTERRUPTED)
    if stopped_later:
        assert kanban_host_stop.record_owner_stop(4242) == [tid]
    assert kbd.detect_crashed_workers(conn) == [tid]
    assert _state(conn, tid) == ("ready", 1)


def test_a_busy_board_never_holds_up_the_stop(conn, monkeypatch):
    monkeypatch.setattr(kanban_host_stop, "_BUSY_TIMEOUT_SECONDS", 0.05)
    _running(conn, owner_pid=4242)
    with kb.write_txn(conn):
        assert kanban_host_stop.record_owner_stop(4242) == []


def _stopped_run(conn, tid):
    task = _claim(conn, tid)
    assert kanban_host_stop.record_worker_stop(kb.kanban_db_path(), _params(task))
    kbd.detect_crashed_workers(conn)


def test_a_card_stopped_over_and_over_is_held_with_the_reason(conn):
    """A card that itself runs `hermes gateway restart` used to be requeued forever."""
    tid = kb.create_task(conn, title="card", assignee="default")
    for _ in range(kanban_host_stop.HOST_STOP_LIMIT - 1):
        _stopped_run(conn, tid)
        assert _state(conn, tid) == ("ready", 0)
    _stopped_run(conn, tid)
    assert _state(conn, tid)[0] == "blocked"
    assert kbd.detect_crashed_workers._last_auto_blocked == [tid]
    kb.recompute_ready(conn)
    assert _state(conn, tid)[0] == "blocked"  # not promoted back in the same tick
    reason = conn.execute("SELECT last_failure_error FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    assert "stopped 10 times in a row" in reason and "gateway restart" in reason

    assert kb.unblock_task(conn, tid)  # a person looked at it: the count starts again
    _stopped_run(conn, tid)
    assert _state(conn, tid) == ("ready", 0)


@pytest.mark.parametrize(("ending", "restarts"), [
    ("crash", True), ("desktop_quit", True), ("reassign", True), ("rate_limited", False), ("stale_claim", False)])
def test_what_starts_the_count_again(conn, ending, restarts):
    tid = kb.create_task(conn, title="card", assignee="default")
    for _ in range(3):
        _stopped_run(conn, tid)
    assert kanban_host_stop.stop_streak(conn, tid) == 3
    if ending == "crash":
        _claim(conn, tid)
        assert kbd.detect_crashed_workers(conn) == [tid]
    elif ending == "desktop_quit":  # what the CN Desktop does with its running cards before it stops anything
        _claim(conn, tid)
        assert kb.reclaim_task(conn, tid, reason="desktop_exit")
    elif ending == "reassign":
        assert kb.assign_task(conn, tid, "other")
    else:
        kind = "rate_limited" if ending == "rate_limited" else "reclaimed"
        with kb.write_txn(conn):
            kb._append_event(conn, tid, kind, {"stale_lock": "x"})
    assert kanban_host_stop.stop_streak(conn, tid) == (0 if restarts else 3)


@pytest.mark.asyncio
async def test_a_stopping_gateway_marks_its_cards_before_it_drains(conn):
    from types import SimpleNamespace
    from gateway.run_shutdown import GatewayShutdownMixin

    tid, task = _running(conn, owner_pid=os.getpid())

    class _Stop(Exception):
        pass

    def reached():  # the step right after the marking
        raise _Stop

    runner = SimpleNamespace(_restart_requested=False, _clear_plugin_message_injector=lambda: None,
                             _mark_api_runs_shutdown_requested=reached)
    with pytest.raises(_Stop):
        await GatewayShutdownMixin._stop_begin_teardown(
            runner, GatewayShutdownMixin._StopContext(deferred_count=lambda: 0))
    assert kanban_host_stop.host_stopped(conn, tid, task.claim_lock)


_WORKER = """
import json, os, sys, time
from hermes_cli import kanban_worker_client as client
async def run(params, db):
    open(sys.argv[1], "w").close()
    time.sleep(60)
client.run = run
sys.exit(client.main())
"""


@pytest.mark.platforms("posix")
@pytest.mark.parametrize(("sig", "counted"), [(signal.SIGTERM, 0), (signal.SIGKILL, 1)])
def test_a_worker_told_to_stop_is_not_counted_and_a_killed_one_is(conn, tmp_path, sig, counted):
    tid = kb.create_task(conn, title="card", assignee="default")
    task = kb.claim_task(conn, tid)
    ready = tmp_path / "ready"
    root = Path(__file__).resolve().parents[2]
    worker = subprocess.Popen(
        [sys.executable, "-c", _WORKER, str(ready)], cwd=root,
        env={**os.environ, "PYTHONPATH": str(root), "HERMES_KANBAN_BOARD": "default", "HERMES_KANBAN_TASK": tid,
             "HERMES_KANBAN_RUN_ID": str(task.current_run_id), "HERMES_KANBAN_CLAIM_LOCK": task.claim_lock,
             "HERMES_KANBAN_DB": str(kb.kanban_db_path())},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_until(ready.exists, timeout=60, what="the worker to run")
        worker.send_signal(sig)
        worker.wait(timeout=10)
    finally:
        worker.kill()
        worker.wait()
    assert kbd.detect_crashed_workers(conn) == ([tid] if counted else [])
    assert _state(conn, tid) == ("ready", counted)
