"""CN fork P-100: failed turns are durable and history rows carry turn identity.

* A turn that ends in error (returned error result or dispatcher exception)
  leaves one ``turn_failures`` record with status and error type, written
  before its terminal frame, idempotent per turn.
* The rows a turn wrote are labelled ``turn_id`` / ``message_id`` (and the
  prompt's ``client_message_id``, and the ``session_seq`` watermark) inside
  ``display_metadata`` (same namespace as the live events); REST history
  returns them at the top level of every row.
* History reads return failures only when asked (``include_failed_turns``),
  as a ``status: "error"`` message placed after the row the session had when
  the turn failed; without the flag no row is added (old clients).
"""

from __future__ import annotations

import json
import threading
import types

import pytest

import hermes_state_turns as turns
import tui_gateway.server as srv
from hermes_state import SessionDB
from tui_gateway import event_envelope, event_replay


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


def _meta(store, row_id):
    with turns._holder(store)._read_ctx() as conn:  # v0.23.6: SessionDB is a facade
        raw = conn.execute(
            "SELECT display_metadata FROM messages WHERE id = ?", (row_id,)
        ).fetchone()[0]
    return json.loads(raw) if raw else {}


# ── Store level ────────────────────────────────────────────────────────


def test_record_and_read_back_a_failure(db):
    db.create_session(session_id="s1", source="desktop")
    user_row = db.append_message(session_id="s1", role="user", content="hi")

    record_id = turns.record_turn_failure(
        db,
        session_id="s1",
        turn_id="turn_a",
        error="HTTP 400: invalid request",
        error_surface={"layer": "provider", "code": "format_error", "retryable": False},
        partial_text="",
        user_text="hi",
    )
    assert isinstance(record_id, int)
    # Idempotent per turn: the watchdog and the turn thread may both report.
    assert (
        turns.record_turn_failure(db, session_id="s1", turn_id="turn_a", error="again")
        is None
    )

    (failure,) = turns.get_turn_failures(db, ["s1"])
    assert failure["status"] == "error"
    assert failure["error_type"] == "format_error"
    assert failure["error_layer"] == "provider"
    assert failure["retryable"] is False
    assert failure["error"] == "HTTP 400: invalid request"
    assert failure["turn_id"] == "turn_a"
    assert failure["message_id"] == "turn_a:assistant"
    assert failure["display_kind"] == "turn_error"
    assert failure["after_message_id"] == user_row
    assert failure["user_text"] == "hi"
    assert failure["http_status"] == 400
    assert failure["id"] == -record_id  # never a messages row id


def test_failure_is_kept_out_of_model_context_and_counts(db):
    db.create_session(session_id="s1", source="desktop")
    db.append_message(session_id="s1", role="user", content="hi")
    turns.record_turn_failure(db, session_id="s1", turn_id="turn_a", error="boom")

    conversation = db.get_messages_as_conversation("s1")
    assert [m["role"] for m in conversation] == ["user"]
    assert len(db.get_messages("s1")) == 1
    assert db.get_session("s1")["message_count"] == 1


def test_unknown_session_and_text_classification(db):
    assert turns.record_turn_failure(db, session_id="ghost", turn_id="t", error="x") is None
    assert (
        turns.classify_error_type(
            "'m' is declared by multiple configured providers (a, b).", None
        )
        == "provider_ambiguous"
    )
    assert turns.classify_error_type("weird", None) == "unknown"
    assert turns.classify_error_type("weird", {"code": "rate_limit"}) == "rate_limit"


@pytest.mark.parametrize(
    "error, surface, expected",
    [
        # A custom endpoint's 401 arrives with an unclassified descriptor
        # (seen live against Strata): the status in the text decides.
        ("HTTP 401: missing or wrong API key", {"layer": "provider", "code": "unknown"}, "auth"),
        ("Error code: 429 - too many requests", None, "rate_limit"),
        ("upstream status_code=503", None, "overloaded"),
        ("HTTP 418: teapot", None, "http_418"),
        # A classified descriptor always wins over the text.
        ("HTTP 401: nope", {"code": "auth_permanent"}, "auth_permanent"),
        # A bare number is not a status.
        ("retry after 500 ms", None, "unknown"),
        ("Request timed out", {"code": "unknown"}, "timeout"),
    ],
)
def test_http_status_fallback_classification(error, surface, expected):
    assert turns.classify_error_type(error, surface) == expected


def test_deleting_the_session_removes_its_failures(db):
    db.create_session(session_id="s1", source="desktop")
    turns.record_turn_failure(db, session_id="s1", turn_id="turn_a", error="boom")
    db.delete_session("s1")
    assert turns.get_turn_failures(db, ["s1"]) == []


def test_tag_turn_messages_labels_only_this_turns_rows(db):
    db.create_session(session_id="s1", source="desktop")
    old = db.append_message(
        session_id="s1",
        role="user",
        content="earlier",
        display_metadata={"reactions": {"👍": 1}},
    )
    watermark = turns.max_message_id(db, "s1")
    ask = db.append_message(session_id="s1", role="user", content="do it")
    call = db.append_message(
        session_id="s1",
        role="assistant",
        content="",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
    )
    tool = db.append_message(session_id="s1", role="tool", content="ok", tool_call_id="c1")
    reply = db.append_message(
        session_id="s1",
        role="assistant",
        content="done",
        display_metadata={"reactions": {"❤️": 1}},
    )
    # A compaction carry-forward of an old row keeps its old timestamp.
    carried = db.append_message(session_id="s1", role="user", content="older ask", timestamp=1.0)

    assert turns.tag_turn_messages(db, ["s1"], "turn_b", after_id=watermark, min_timestamp=1000.0) == 4

    assert _meta(db, old) == {"reactions": {"👍": 1}}
    assert _meta(db, ask) == {"turn_id": "turn_b", "message_id": "turn_b:user"}
    assert _meta(db, call)["message_id"] == "turn_b:assistant"
    assert _meta(db, tool)["message_id"] == "turn_b:assistant"
    # Existing display metadata (reactions) is preserved.
    assert _meta(db, reply) == {
        "reactions": {"❤️": 1},
        "turn_id": "turn_b",
        "message_id": "turn_b:assistant",
    }
    assert _meta(db, carried) == {}
    # Already-labelled rows are never relabelled by a later turn.
    assert turns.tag_turn_messages(db, ["s1"], "turn_c", after_id=watermark) == 1
    assert _meta(db, ask)["turn_id"] == "turn_b"
    assert _meta(db, carried)["turn_id"] == "turn_c"


def test_tagging_records_client_message_id_and_seq_watermark(db):
    db.create_session(session_id="s1", source="desktop")
    ask = db.append_message(session_id="s1", role="user", content="do it")
    reply = db.append_message(session_id="s1", role="assistant", content="done")
    seq = {"session_seq": 41, "seq_epoch": "e1", "seq_session_id": "rt-1"}

    turns.tag_turn_messages(db, ["s1"], "t1", after_id=0, client_message_id="cm-9", seq=seq)

    assert _meta(db, ask) == {
        "turn_id": "t1", "message_id": "t1:user", "client_message_id": "cm-9", **seq,
    }
    # The client id names the prompt only.
    assert _meta(db, reply) == {"turn_id": "t1", "message_id": "t1:assistant", **seq}

    promoted = turns.promote_turn_identity({"id": ask, "display_metadata": _meta(db, ask)})
    assert {k: promoted[k] for k in turns.ROW_IDENTITY_KEYS} == {
        "turn_id": "t1", "message_id": "t1:user", "client_message_id": "cm-9", **seq,
    }
    legacy = turns.promote_turn_identity({"id": 1, "content": "old row"})
    assert {k: legacy[k] for k in turns.ROW_IDENTITY_KEYS} == dict.fromkeys(turns.ROW_IDENTITY_KEYS)
    assert turns.identity_by_row_id(db, [ask, reply, 999]) == {
        ask: {"turn_id": "t1", "message_id": "t1:user", "client_message_id": "cm-9", **seq},
        reply: {"turn_id": "t1", "message_id": "t1:assistant", **seq},
    }


def test_merge_places_failures_by_anchor_and_page_edges():
    page = [{"id": 10}, {"id": 11}, {"id": 14}]
    failures = [
        {"after_message_id": 5, "turn_failure_id": 1, "content": "before"},
        {"after_message_id": 11, "turn_failure_id": 2, "content": "inside"},
        {"after_message_id": 14, "turn_failure_id": 3, "content": "at-end"},
        {"after_message_id": 20, "turn_failure_id": 4, "content": "after"},
    ]

    def order(merged):
        return [m.get("id", m.get("content")) for m in merged]

    assert order(turns.merge_turn_failures(page, failures)) == [
        "before", 10, 11, "inside", 14, "at-end", "after",
    ]
    middle = turns.merge_turn_failures(
        page, failures, include_before_first=False, include_after_last=False
    )
    assert order(middle) == [10, 11, "inside", 14, "at-end"]
    assert turns.merge_turn_failures(page, []) is page


def test_reads_tolerate_a_store_without_the_table(tmp_path):
    class _NoTable:
        def _read_ctx(self):
            import contextlib
            import sqlite3

            @contextlib.contextmanager
            def _ctx():
                conn = sqlite3.connect(":memory:")
                try:
                    yield conn
                finally:
                    conn.close()

            return _ctx()

    assert turns.get_turn_failures(_NoTable(), ["s1"]) == []
    assert turns.get_turn_failures(object(), ["s1"]) == []


# ── Through the real turn path ─────────────────────────────────────────


class _InlineThread:
    def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


class _Socket:
    def __init__(self):
        self.frames: list[dict] = []

    def write(self, obj):
        self.frames.append(json.loads(json.dumps(obj)))
        return True


@pytest.fixture
def turn_env(monkeypatch, tmp_path):
    monkeypatch.setattr(srv.threading, "Thread", _InlineThread)
    monkeypatch.setattr(srv, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(srv, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(srv, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(srv, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(srv, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(srv, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_get_usage", lambda agent: {})


def _run_turn(store, key, run_conversation, sid="p100-fail"):
    socket = _Socket()
    agent = types.SimpleNamespace(
        session_id=key,
        provider="custom",
        model="strata-test",
        _session_db=store,
        run_conversation=run_conversation,
        clear_interrupt=lambda: None,
    )
    session = {
        "agent": agent,
        "session_key": key,
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": True,
        "attached_images": [],
        "image_counter": 0,
        "cols": 80,
        "slash_worker": None,
        "show_reasoning": False,
        "tool_progress_mode": "all",
        "inflight_turn": None,
        "transport": socket,
    }
    srv._sessions[sid] = session
    try:
        srv._run_prompt_submit("rid", sid, session, "write a poem")
    finally:
        srv._sessions.pop(sid, None)
    return [f["params"] for f in socket.frames]


def test_returned_error_turn_is_stored_before_its_terminal_frame(db, turn_env):
    db.create_session(session_id="k1", source="desktop")
    seen_at_complete: list = []

    def _run(message, stream_callback=None, **kwargs):
        db.append_message(session_id="k1", role="user", content=message)
        return {
            "final_response": "",
            "error": "HTTP 400: model does not support tools",
            "failed": True,
            "failure_reason": "format_error",
        }

    original_emit = srv._emit

    def _spy(event, sid, payload=None):
        if event == "message.complete":
            seen_at_complete.append(turns.get_turn_failures(db, ["k1"]))
        return original_emit(event, sid, payload)

    srv._emit = _spy
    try:
        frames = _run_turn(db, "k1", _run)
    finally:
        srv._emit = original_emit

    complete = [p for p in frames if p["type"] == "message.complete"][-1]
    assert complete["payload"]["status"] == "error"
    turn_id = complete["turn_id"]

    (failure,) = turns.get_turn_failures(db, ["k1"])
    assert failure["turn_id"] == turn_id
    assert failure["message_id"] == complete["message_id"] == f"{turn_id}:assistant"
    assert failure["error_type"] == "format_error"
    assert failure["error_layer"] == "provider"
    assert failure["retryable"] is False
    assert failure["user_text"] == "write a poem"
    # The copy the live terminal frame showed.
    assert failure["display_text"] == complete["payload"]["text"]
    # Written before the terminal frame left the gateway.
    assert seen_at_complete and len(seen_at_complete[0]) == 1
    # The watermark names this runtime session's numbering, below the
    # terminal frame's own seq.
    assert failure["seq_session_id"] == "p100-fail"
    assert failure["seq_epoch"] == event_replay.replay_epoch()
    assert 0 < failure["session_seq"] < complete["session_seq"]

    (user_row,) = db.get_messages("k1")
    assert user_row["display_metadata"] == {
        "turn_id": turn_id,
        "message_id": f"{turn_id}:user",
        "session_seq": failure["session_seq"],
        "seq_epoch": event_replay.replay_epoch(),
        "seq_session_id": "p100-fail",
    }


def test_exception_turn_is_stored_with_gateway_error_type(db, turn_env):
    db.create_session(session_id="k2", source="desktop")

    def _boom(message, stream_callback=None, **kwargs):
        if stream_callback is not None:
            stream_callback("half an ans")
        raise RuntimeError("dispatcher bug")

    frames = _run_turn(db, "k2", _boom, sid="p100-exc")
    complete = [p for p in frames if p["type"] == "message.complete"][-1]

    (failure,) = turns.get_turn_failures(db, ["k2"])
    assert failure["turn_id"] == complete["turn_id"]
    assert failure["error_layer"] == "gateway"
    assert failure["error_type"] == "RuntimeError"
    assert failure["content"] == "half an ans"


def test_successful_turn_labels_rows_and_stores_no_failure(db, turn_env):
    db.create_session(session_id="k3", source="desktop")

    def _ok(message, stream_callback=None, **kwargs):
        db.append_message(session_id="k3", role="user", content=message)
        db.append_message(session_id="k3", role="assistant", content="roses")
        return {"final_response": "roses"}

    frames = _run_turn(db, "k3", _ok, sid="p100-ok")
    turn_id = [p for p in frames if p["type"] == "message.complete"][-1]["turn_id"]

    assert turns.get_turn_failures(db, ["k3"]) == []
    assert [m["display_metadata"]["message_id"] for m in db.get_messages("k3")] == [
        f"{turn_id}:user",
        f"{turn_id}:assistant",
    ]


# ── History APIs ───────────────────────────────────────────────────────


@pytest.fixture
def web_client(monkeypatch, _isolate_hermes_home):
    try:
        from starlette.testclient import TestClient
    except ImportError:  # pragma: no cover
        pytest.skip("fastapi/starlette not installed")

    import hermes_state
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from hermes_constants import get_hermes_home

    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", get_hermes_home() / "state.db")
    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


def _seed_failed_turn(store, session_id):
    store.create_session(session_id=session_id, source="desktop")
    store.append_message(session_id=session_id, role="user", content="first")
    store.append_message(session_id=session_id, role="assistant", content="fine")
    watermark = turns.max_message_id(store, session_id)
    store.append_message(session_id=session_id, role="user", content="second")
    turns.tag_turn_messages(store, [session_id], "turn_f", after_id=watermark)
    turns.record_turn_failure(
        store,
        session_id=session_id,
        turn_id="turn_f",
        error="HTTP 429: rate limited",
        error_surface={"layer": "provider", "code": "rate_limit", "retryable": True},
        user_text="second",
        client_message_id="cm-f",
    )


def test_rest_history_rows_carry_identity_and_failures_only_when_asked(web_client):
    store = SessionDB()
    try:
        _seed_failed_turn(store, "rest-failed")
    finally:
        store.close()

    plain = web_client.get("/api/sessions/rest-failed/messages").json()["messages"]
    # No row is added without the flag (old clients see the same rows) ...
    assert [m["content"] for m in plain] == ["first", "fine", "second"]
    assert all(m["id"] > 0 for m in plain)
    # ... but every row names its turn (None for rows from before P-100).
    for row in plain:
        assert set(turns.ROW_IDENTITY_KEYS) <= set(row)
    assert [m["turn_id"] for m in plain] == [None, None, "turn_f"]
    assert plain[2]["message_id"] == "turn_f:user"

    rows = web_client.get(
        "/api/sessions/rest-failed/messages?include_failed_turns=true"
    ).json()["messages"]
    assert [m["role"] for m in rows] == ["user", "assistant", "user", "assistant"]
    failure = rows[-1]
    assert failure["status"] == "error"
    assert failure["error_type"] == "rate_limit"
    assert failure["http_status"] == 429
    assert failure["display_text"] == "Error: HTTP 429: rate limited"
    assert failure["retryable"] is True
    assert failure["turn_id"] == "turn_f"
    assert failure["message_id"] == "turn_f:assistant"
    assert failure["client_message_id"] == "cm-f"
    assert failure["id"] < 0


def test_rest_history_pages_place_failure_on_the_right_page(web_client):
    store = SessionDB()
    try:
        _seed_failed_turn(store, "rest-paged")
    finally:
        store.close()

    oldest = web_client.get(
        "/api/sessions/rest-paged/messages?include_failed_turns=true&limit=2&offset=0&order=oldest"
    ).json()["messages"]
    newest = web_client.get(
        "/api/sessions/rest-paged/messages?include_failed_turns=true&limit=2&offset=0&order=latest"
    ).json()["messages"]
    assert all(m.get("status") != "error" for m in oldest)
    assert newest[-1]["status"] == "error"


def test_session_history_rpc_identity_and_failure_opt_in(db, monkeypatch):
    _seed_failed_turn(db, "rpc-failed")
    session = {"session_key": "rpc-failed", "history": [], "history_lock": threading.Lock()}
    srv._sessions["p100-hist"] = session
    import contextlib

    @contextlib.contextmanager
    def _db_for(_session):
        yield db._store  # v0.23.6: gateway handlers take the Persistence handle, not the SessionDB facade

    monkeypatch.setattr(srv, "_session_db", _db_for)
    try:
        legacy = srv._methods["session.history"](1, {"session_id": "p100-hist"})["result"]
        turned = srv._methods["session.history"](
            1, {"session_id": "p100-hist", "include_failed_turns": True}
        )["result"]
    finally:
        srv._sessions.pop("p100-hist", None)

    assert [m["text"] for m in legacy["messages"]] == ["first", "fine", "second"]
    # Unlabelled rows keep their exact old shape; labelled rows name their turn.
    assert ["turn_id" in m for m in legacy["messages"]] == [False, False, True]
    assert legacy["messages"][2]["message_id"] == "turn_f:user"
    failure = turned["messages"][-1]
    assert failure["status"] == "error"
    assert failure["text"] == ""
    assert failure["error_type"] == "rate_limit"
    assert turned["messages"][2]["turn_id"] == "turn_f"
