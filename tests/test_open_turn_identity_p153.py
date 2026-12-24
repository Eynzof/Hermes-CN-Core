"""CN fork P-153: a history read in the middle of a turn names the running turn.

Rows are labelled in the store only when their turn ends (P-100). Until then a
client that refetched history got the running turn's rows without ``turn_id``
and had to guess which live reply they were, which is how the Desktop drew one
reply twice. The read now returns the ids the end of the turn will store, plus
``turn_open``, and writes nothing.
"""

from __future__ import annotations

import contextlib
import json
import threading

import pytest

import hermes_state_turns as turns
import tui_gateway.server as srv
from hermes_state import SessionDB
from tests import test_turn_failures_p100 as p100
from tui_gateway import event_envelope, event_replay
from tui_gateway.session_history import open_turn_for

# Fixtures shared with the P-100 tests.
turn_env = p100.turn_env
web_client = p100.web_client


@pytest.fixture(autouse=True)
def _clean_protocol_state():
    event_replay.reset_replay_state()
    event_envelope.reset_turn_state()
    yield
    event_envelope.reset_turn_state()


@pytest.fixture
def db(tmp_path):
    store = SessionDB(db_path=tmp_path / "state.db")
    yield store
    store.close()


def _call(call_id):
    return [{"id": call_id, "type": "function", "function": {"name": "tool_call", "arguments": "{}"}}]


def _stored_labels(store, session_id):
    return [(m.get("display_metadata") or {}).get("turn_id") for m in store.get_messages(session_id)]


@contextlib.contextmanager
def _running(key, **turn):
    session = {"session_key": key, "running": True, "history": [], "history_lock": threading.Lock(),
               "inflight_turn": {"turn_id": "turn_open", "started_at": None, **turn}}
    srv._sessions["p153"] = session
    try:
        yield session
    finally:
        srv._sessions.pop("p153", None)


def test_rows_read_mid_turn_carry_the_ids_the_turn_end_stores(db, turn_env, monkeypatch):
    # ``turn_env`` runs threads inline, which deadlocks the macOS-only deleted-WAL scan (it starts one).
    monkeypatch.setattr("persistence.sqlite._state.dbfile.iter_deleted_sqlite_sidecar_holders", lambda _path: [])
    db.create_session(session_id="k", source="desktop")
    db.append_message(session_id="k", role="user", content="old ask")
    db.append_message(session_id="k", role="assistant", content="old reply")
    seen = {}

    def _run(message, stream_callback=None, **kwargs):
        db.append_message(session_id="k", role="user", content=message)
        db.append_message(session_id="k", role="assistant", content="", tool_calls=_call("c1"))
        db.append_message(session_id="k", role="tool", content="ok", tool_call_id="c1")
        db.append_message(session_id="k", role="user", content="a correction")
        open_turn = open_turn_for(["k"])
        seen.update(turns.open_turn_identities(db, ["k"], open_turn))
        seen["stored"] = _stored_labels(db, "k")
        return {"final_response": "done"}

    frames = p100._run_turn(db, "k", _run)
    assert seen.pop("stored") == [None] * 6, "a read must not write labels"
    assert open_turn_for(["k"]) is None

    turn_id = [p for p in frames if p["type"] == "message.complete"][-1]["turn_id"]
    after = {m["id"]: m["display_metadata"] for m in db.get_messages("k") if m.get("display_metadata")}
    assert set(seen) == set(after)
    assert all(row["turn_open"] is True for row in seen.values())
    assert {i: (r["turn_id"], r["message_id"]) for i, r in seen.items()} == {
        i: (m["turn_id"], m["message_id"]) for i, m in after.items()}
    assert [r["message_id"] for r in seen.values()] == [
        f"{turn_id}:user", f"{turn_id}:assistant", f"{turn_id}:assistant", f"{turn_id}:user:1"]


def test_prompt_row_stored_at_submit_is_named_before_the_turn_thread_starts():
    with _running("k") as session:
        assert open_turn_for(["k"]) is None  # no row of this turn can exist yet
        session["_submit_user_row"] = {"_row_id": 7}
        assert open_turn_for(["k"])["after_id"] == 6


@pytest.mark.parametrize("change", [
    {"running": False}, {"session_key": "other"}, {"inflight_turn": None},
    {"inflight_turn": {"turn_id": "t", "db_watermark": 1, "outcome_recorded": True}},
])
def test_no_open_turn(change):
    with _running("k", db_watermark=1) as session:
        assert open_turn_for(["k"])["turn_id"] == "turn_open"
        session.update(change)
        assert open_turn_for(["k"]) is None


def test_compaction_mid_turn_leaves_carried_rows_and_other_turns_alone(db):
    db.create_session(session_id="k", source="desktop")
    carried = db.append_message(session_id="k", role="user", content="carried", timestamp=100.0)
    labelled = db.append_message(session_id="k", role="assistant", content="earlier", timestamp=1000.0)
    turns.tag_turn_messages(db, ["k"], "turn_before", after_id=carried)
    mine = db.append_message(session_id="k", role="assistant", content="now", timestamp=1001.0)
    found = turns.open_turn_identities(db, ["k"], {
        "turn_id": "turn_open", "after_id": 0, "min_timestamp": 995.0, "client_message_id": None,
        "session_ids": ["k"]})
    assert list(found) == [mine] and labelled not in found


def test_a_prompt_queued_behind_the_turn_is_not_part_of_it(db):
    from persistence.conversation.messages import QUEUED_PROMPT_METADATA_KEY

    db.create_session(session_id="k", source="desktop")
    ask = db.append_message(session_id="k", role="user", content="ask")
    queued = db.append_message(
        session_id="k", role="user", content="next", display_metadata={QUEUED_PROMPT_METADATA_KEY: True})
    reply = db.append_message(session_id="k", role="assistant", content="reply")
    open_turn = {"turn_id": "t", "after_id": 0, "session_ids": ["k"]}
    assert list(turns.open_turn_identities(db, ["k"], open_turn)) == [ask, reply]
    turns.tag_turn_messages(db, ["k"], "t", after_id=0)
    assert "turn_id" not in _meta_of(db, queued)


def _meta_of(store, row_id):
    return next(m for m in store.get_messages("k") if m["id"] == row_id).get("display_metadata") or {}


def test_lookup_tolerates_a_store_without_sql():
    assert turns.open_turn_identities(object(), ["k"], {
        "turn_id": "t", "after_id": 0, "session_ids": ["k"]}) == {}


def _seed_open(store, key):
    store.create_session(session_id=key, source="desktop")
    store.append_message(session_id=key, role="user", content="first")
    store.append_message(session_id=key, role="assistant", content="fine")
    watermark = turns.max_message_id(store, key)
    turns.tag_turn_messages(store, [key], "turn_done", after_id=0)
    store.append_message(session_id=key, role="user", content="second")
    store.append_message(session_id=key, role="assistant", content="", tool_calls=_call("c1"))
    return watermark


def test_rest_history_names_the_running_turn(web_client):
    store = SessionDB()
    try:
        watermark = _seed_open(store, "rest-open")
    finally:
        store.close()

    url = "/api/sessions/rest-open/messages"
    with _running("rest-open", db_watermark=watermark, client_message_id="cm-1"):
        rows = web_client.get(url).json()["messages"]
        # A page that starts inside the turn numbers its rows the same way.
        tail = web_client.get(f"{url}?limit=1&order=latest").json()["messages"]
    assert [m["turn_id"] for m in rows] == ["turn_done", "turn_done", "turn_open", "turn_open"]
    assert [m.get("turn_open") for m in rows] == [None, None, True, True]
    assert [m["message_id"] for m in rows[2:]] == ["turn_open:user", "turn_open:assistant"]
    assert rows[2]["client_message_id"] == "cm-1"
    assert tail[0]["message_id"] == "turn_open:assistant"

    # Nothing running: the shape is what it was.
    idle = web_client.get(url).json()["messages"]
    assert [m["turn_id"] for m in idle] == ["turn_done", "turn_done", None, None]
    assert all("turn_open" not in m for m in idle)


def test_session_history_rpc_names_the_running_turn(db, monkeypatch):
    watermark = _seed_open(db, "rpc-open")

    @contextlib.contextmanager
    def _db_for(_session):
        yield db._store

    monkeypatch.setattr(srv, "_session_db", _db_for)
    with _running("rpc-open", db_watermark=watermark):
        rows = srv._methods["session.history"](1, {"session_id": "p153"})["result"]["messages"]
    assert [m.get("turn_id") for m in rows[:3]] == ["turn_done", "turn_done", "turn_open"]
    assert rows[2]["turn_open"] is True
    json.dumps(rows)
