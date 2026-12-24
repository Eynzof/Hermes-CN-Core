"""[CN-fork] P-148: an attempt the host ended on purpose is not the card's failure.

Quitting the desktop app or stopping the gateway ends the workers of running cards. The dead-worker
sweep used to book each as a crash: two quits in a row blocked a card, and three cards running at one
quit were all blocked at once as a systemic failure. The side that stops on purpose now says so in a
run-scoped ``host_stopped`` event, and the sweep requeues that run without counting it.

Two writers, both only on a deliberate stop:

* the gateway, at the start of its own shutdown, for the attempts it admitted;
* the worker client, on SIGTERM.

A crash, an OOM kill, SIGKILL and ``taskkill /F`` write nothing, so they are still counted. The event
is keyed to the run and its claim, never read from the worker's log: the log is appended across runs,
so an earlier attempt's trailer would hide a later attempt's crash.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3

logger = logging.getLogger(__name__)

HOST_STOPPED_EVENT = "host_stopped"
# What an interpreter records for a turn that was interrupted (``turn_exit.turn_exit_code``). It is the only
# recorded code a stop can cause: an interpreter ended by a signal or by ``TerminateProcess`` records nothing.
INTERRUPTED_EXIT_CODE = 130
# Stops in a row before the card waits for a person. An uncounted stop has to end somewhere: a card
# whose own work restarts the gateway would otherwise run, and spend tokens, forever. Ten is far past
# ordinary quits: the CN Desktop hands its running cards back before it stops anything, which does not
# count here, and any other ending of a run starts the count again.
HOST_STOP_LIMIT = 10
# What starts the count again. Not listed, because they say nothing either way: a quota wall, a refused
# spawn, a claim the dispatcher itself took back.
_STREAK_ENDINGS = ("completed", "blocked", "unblocked", "gave_up", "crashed", "protocol_violation", "timed_out",
                   "stale", "review_requested", "changes_requested", "review_reopened", "status", "assigned",
                   "scheduled", "dependency_wait", "block_loop_detected")
# A stop is on a deadline (launchd, systemd, the desktop's own force-kill), so never the board's
# normal busy timeout (up to 120 s).
_BUSY_TIMEOUT_SECONDS = 1.0


@contextlib.contextmanager
def _short_write(db: Path):
    """A write transaction on an existing board that gives up quickly and never creates the file."""
    conn = sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=rw", uri=True,
                           timeout=_BUSY_TIMEOUT_SECONDS, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def _record(conn, task_id: str, run_id: int, claim_lock: str, by: str) -> bool:
    """Append the event while that exact run still holds the card."""
    row = conn.execute("SELECT 1 FROM tasks WHERE id=? AND status='running' AND current_run_id=? AND claim_lock=?",
                       (task_id, run_id, claim_lock)).fetchone()
    if row is None:
        return False
    from hermes_cli import kanban_db as kb
    kb._append_event(conn, task_id, HOST_STOPPED_EVENT, {"by": by, "claim_lock": claim_lock}, run_id=run_id)
    return True


def record_worker_stop(db, params) -> bool:
    """The worker client was told to stop. Best effort: without the event the run counts as a crash."""
    try:
        with _short_write(Path(db)) as conn:
            return _record(conn, params["task_id"], params["run_id"], params["claim_lock"], "worker_sigterm")
    except (sqlite3.Error, OSError, KeyError):
        return False


def record_owner_stop(pid: int | None = None) -> list[str]:
    """This gateway is shutting down: mark every running attempt it admitted, on every live board.

    Never raises; a board that is busy or unreadable is skipped (its cards count as before)."""
    from hermes_cli import kanban_db as kb
    pid = os.getpid() if pid is None else pid
    marked: list[str] = []
    try:
        dbs = {Path(kb.kanban_db_path(board=meta["slug"])) for meta in kb.list_boards(include_archived=False)}
    except (OSError, ValueError, KeyError):
        logger.debug("kanban host stop: boards unreadable", exc_info=True)
        return marked
    for db in sorted(dbs):
        if not db.is_file():
            continue
        try:
            with _short_write(db) as conn:
                rows = conn.execute(
                    "SELECT t.id, t.current_run_id, t.claim_lock, e.payload FROM tasks t JOIN task_events e "
                    "ON e.task_id=t.id AND e.run_id=t.current_run_id AND e.kind='owner_admitted' "
                    "WHERE t.status='running' AND t.claim_lock IS NOT NULL ORDER BY e.id").fetchall()
                admitted = {row["id"]: row for row in rows}  # the newest marker of the run
                for row in admitted.values():
                    if _payload(row["payload"]).get("pid") == pid and _record(
                            conn, row["id"], row["current_run_id"], row["claim_lock"], "gateway_shutdown"):
                        marked.append(row["id"])
        except (sqlite3.Error, OSError):
            logger.debug("kanban host stop: %s not marked", db, exc_info=True)
    if marked:
        logger.info("Kanban: %d running card(s) stopped with this gateway go back to the queue uncounted: %s",
                    len(marked), ", ".join(marked))
    return marked


def _payload(raw) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _claim_events(conn, task_id: str, kind: str, claim_lock) -> list[int]:
    """The ids, oldest first, of the current run's ``kind`` events written under this claim."""
    return [row["id"] for row in conn.execute(
        "SELECT e.id, e.payload FROM task_events e JOIN tasks t ON t.current_run_id=e.run_id "
        "WHERE t.id=? AND e.task_id=t.id AND e.kind=? ORDER BY e.id", (task_id, kind))
        if claim_lock and _payload(row["payload"]).get("claim_lock") == claim_lock]


def host_stopped(conn, task_id: str, claim_lock) -> bool:
    """Whether the host said it stopped the task's CURRENT run, under this claim."""
    return bool(_claim_events(conn, task_id, HOST_STOPPED_EVENT, claim_lock))


def ended_by_host(conn, task_id: str, claim_lock, exit_code) -> bool:
    """Whether the current run ended because the host stopped it; ``exit_code`` is its recorded result, or None.

    A run's own result outranks a stop that arrived while it was finishing, with one exception: a stopping
    gateway interrupts the turn, and the interpreter lives long enough to record that interruption. So an
    interrupted result written after the stop is the stop's doing; one written before it is not (the user
    stopped the turn). The first stop counts: the worker client may add its own after the result."""
    stops = _claim_events(conn, task_id, HOST_STOPPED_EVENT, claim_lock)
    if exit_code is None or not stops:
        return bool(stops)
    results = _claim_events(conn, task_id, "worker_result", claim_lock)
    return exit_code == INTERRUPTED_EXIT_CODE and bool(results) and stops[0] < results[-1]


def stop_streak(conn, task_id: str) -> int:
    """How many times in a row the host has ended this card's run, since the card last got anywhere
    (its run ended any other way) or a person last touched it (unblocked, moved, reassigned, reclaimed)."""
    marks = ",".join("?" * len(_STREAK_ENDINGS))
    streak = 0
    for row in conn.execute(f"SELECT kind, payload FROM task_events WHERE task_id=? AND kind IN ('reclaimed', {marks}) "
                            "ORDER BY id DESC", (task_id, *_STREAK_ENDINGS)):
        payload = _payload(row["payload"])
        if row["kind"] == "reclaimed" and payload.get("host_stopped"):
            streak += 1
            if streak >= HOST_STOP_LIMIT:
                break
        elif row["kind"] != "reclaimed" or payload.get("manual"):
            break
    return streak


def hold_repeatedly_stopped(conn, task_ids) -> list[str]:
    """Block each card the host has now stopped :data:`HOST_STOP_LIMIT` times in a row; returns them."""
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    held = []
    for task_id in task_ids:
        streak = stop_streak(conn, task_id)
        if streak >= HOST_STOP_LIMIT and _record_task_failure(
                conn, task_id, outcome="reclaimed", force_trip=True, event_payload_extra={"host_stops": streak},
                error=f"The gateway was stopped {streak} times in a row while this card was running. The card's own "
                      "work may be restarting it (for example `hermes gateway restart`). Check the card, then "
                      "unblock it to try again."):
            held.append(task_id)
    return held


def stop_on_sigterm(db, params) -> None:
    """Record the stop, then end at once: the stopping side force-kills after a second or two, and
    unwinding asyncio here would wait for the thread of a dial in progress. On Windows no signal
    arrives (the process is terminated outright); there the gateway's own shutdown writes the event."""
    def handler(signum, _frame):
        recorded = record_worker_stop(db, params)
        with contextlib.suppress(OSError):
            os.write(2, b"\nkanban: worker stopped by the host" + (b"" if recorded else b" (not recorded)") + b"\n")
        os._exit(128 + signum)
    with contextlib.suppress(ValueError):  # only the main thread may install one
        signal.signal(signal.SIGTERM, handler)
