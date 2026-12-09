"""CN fork P-100: gateway event protocol (session_seq / turn_id / message_id /
client_message_id) and reconnect replay through ``session.resume`` + ``since_seq``.

Contract pinned here:

* every session event carries ``session_seq`` (== upstream ``seq``), strictly
  increasing per session;
* every turn-scoped event between a turn's ``message.start`` and its
  ``message.complete`` carries the same ``turn_id``,
  ``message_id == <turn_id>:assistant`` and, when the prompt sent one, its
  ``client_message_id`` (params level); session bookkeeping and side-channel
  events, idle sessions and global broadcasts carry no turn;
* reply frames carry upstream's stream identity in ``payload``
  (``message.start``: turn_id; ``message.delta``: turn_id/segment/offset in
  UTF-16 units; ``message.interim``: turn_id/segment);
* ``gateway.ready`` announces ``cn_event_protocol``;
* a client that drops off mid-turn and resumes with ``since_seq`` gets every
  missed event exactly once (replay + live, deduped by ``session_seq``);
* a watermark from another epoch / runtime session is answered with
  ``reset`` instead of a silently empty replay;
* a resume without ``since_seq`` is byte-for-byte the old response.
"""

from __future__ import annotations

import json
import threading
import types

import pytest

import tui_gateway.server as srv
from tui_gateway import event_envelope, event_replay
from tui_gateway.transport import bind_transport, reset_transport


@pytest.fixture(autouse=True)
def _synthetic_payloads(monkeypatch):
    """[CN-fork] P-100: these frames carry minimal synthetic payloads to exercise the envelope
    (seq / session_seq / turn_id / message_id / client_message_id); upstream v0.23.6 validates
    payloads strictly under HERMES_TEST_ISOLATION, which is not what this module tests."""
    monkeypatch.setattr("tui_gateway.contracts.registry.STRICT", False)


class _Socket:
    """A client transport. ``connected=False`` models a dead WS: writes fail."""

    def __init__(self):
        self.connected = True
        self.frames: list[dict] = []

    def write(self, obj: dict) -> bool:
        if not self.connected:
            return False
        # Snapshot at send time, like bytes on a wire.
        self.frames.append(json.loads(json.dumps(obj)))
        return True

    def close(self) -> None:
        self.connected = False
        # [CN-fork] P-100: upstream v0.23.6 fans a session out to every live peer and reads a peer
        # as dead from _closed (tui_gateway.session_reaper._transport_is_dead), as a real WS sets.
        self._closed = True


@pytest.fixture(autouse=True)
def _clean_protocol_state():
    event_replay.reset_replay_state()
    event_envelope.reset_turn_state()
    yield
    event_replay.reset_replay_state()
    event_envelope.reset_turn_state()


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    (h / "profiles" / "ops").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(h))
    return h


@pytest.fixture
def live_session(home):
    """A live, not-yet-persisted session bound to its first client socket."""
    sid = "p100-live"
    first = _Socket()
    record = {
        "history": [],
        "history_lock": threading.Lock(),
        "last_active": 0.0,
        "pending_title": "Reconnect chat",
        "profile_home": str(home / "profiles" / "ops"),
        "running": True,
        "session_key": "20261204_000000_p100",
        "source": "desktop",
        "transport": first,
        "inflight_turn": None,
    }
    srv._sessions[sid] = record
    yield sid, record, first
    srv._sessions.pop(sid, None)


def _params(frames):
    return [frame["params"] for frame in frames]


def _resume(params, transport):
    token = bind_transport(transport)
    try:
        return srv._methods["session.resume"](1, params)
    finally:
        reset_transport(token)


# ── Envelope stamping ──────────────────────────────────────────────────


def _frame(sid, event_type, payload=None):
    obj = srv._event_frame(event_type, sid, payload)
    event_envelope.stamp(obj)
    return obj["params"]


def test_session_seq_is_monotonic_and_mirrors_seq():
    seen = [_frame("s1", "status.update", {"text": str(i)}) for i in range(5)]
    assert [p["session_seq"] for p in seen] == [1, 2, 3, 4, 5]
    assert all(p["session_seq"] == p["seq"] for p in seen)
    # Per-session numbering.
    assert _frame("s2", "status.update")["session_seq"] == 1


def test_one_turn_shares_turn_id_and_assistant_message_id():
    start = _frame("s1", "message.start")
    body = [
        _frame("s1", kind, {"text": "x"})
        for kind in ("reasoning.delta", "message.delta", "tool.start", "tool.complete", "error")
    ]
    complete = _frame("s1", "message.complete", {"text": "done", "status": "complete"})

    turn_id = start["turn_id"]
    assert len(turn_id) == 32 and int(turn_id, 16) >= 0  # upstream TurnSegments shape
    for params in [start, *body, complete]:
        assert params["turn_id"] == turn_id
        assert params["message_id"] == f"{turn_id}:assistant"
        assert "client_message_id" not in params
    # Upstream stream identity in the reply payloads (stream_segments.py) ...
    assert start["payload"] == {"turn_id": turn_id}
    delta = body[1]["payload"]
    assert delta == {"text": "x", "turn_id": turn_id, "segment": 0, "offset": 0}
    # ... and nowhere else.
    for params in (body[0], body[2], body[3], body[4], complete):
        assert "turn_id" not in params["payload"], params["type"]


def test_reply_payloads_carry_upstream_segment_identity():
    _frame("s1", "message.start")
    caller_payload = {"text": "😀ab"}
    first = _frame("s1", "message.delta", caller_payload)["payload"]
    second = _frame("s1", "message.delta", {"text": "c"})["payload"]
    boundary = _frame("s1", "message.delta", {"text": None})["payload"]
    seal = _frame("s1", "message.interim", {"text": "😀abc", "already_streamed": True})["payload"]
    after = _frame("s1", "message.delta", {"text": "d"})["payload"]

    assert (first["segment"], first["offset"]) == (0, 0)
    # The emoji is two UTF-16 code units, as a JavaScript string counts it.
    assert (second["segment"], second["offset"]) == (0, 4)
    assert boundary == {"text": None}  # a segment boundary carries no text to dedupe
    assert seal["segment"] == 0 and seal["turn_id"] == first["turn_id"]
    assert (after["segment"], after["offset"]) == (1, 0)
    # The caller's dict is never mutated (it may be reused, e.g. for TTS).
    assert caller_payload == {"text": "😀ab"}


def test_client_message_id_rides_every_frame_of_its_turn_only():
    turn = event_envelope.begin_turn("s1", "cm-1")
    start = _frame("s1", "message.start")
    tool = _frame("s1", "tool.start", {"tool_id": "t"})
    error = _frame("s1", "error", {"message": "boom"})
    complete = _frame("s1", "message.complete", {"status": "error"})
    for params in (start, tool, error, complete):
        assert params["turn_id"] == turn
        assert params["client_message_id"] == "cm-1"
    # The next turn (a queued prompt without an id) does not inherit it.
    _frame("s1", "message.start")
    assert "client_message_id" not in _frame("s1", "message.delta", {"text": "x"})


def test_gateway_ready_announces_the_cn_event_protocol(monkeypatch):
    import asyncio

    from tui_gateway import ws as ws_mod

    sent: list = []
    monkeypatch.setattr(srv, "_WS_ORPHAN_REAP_GRACE_S", 0)

    class FakeWS:
        async def accept(self):
            pass

        async def send_text(self, line):
            sent.append(json.loads(line))

        async def receive_text(self):
            raise ws_mod._WebSocketDisconnect()

        async def close(self):
            pass

    asyncio.run(ws_mod.handle_ws(FakeWS()))
    (ready,) = [f for f in sent if (f.get("params") or {}).get("type") == "gateway.ready"]
    payload = ready["params"]["payload"]
    assert payload["cn_event_protocol"] == event_envelope.CN_EVENT_PROTOCOL == 1
    assert payload["replay_epoch"] == event_replay.replay_epoch()


def test_turn_closes_on_complete_and_next_turn_gets_new_id():
    first = _frame("s1", "message.start")["turn_id"]
    _frame("s1", "message.complete", {"status": "complete"})
    idle = _frame("s1", "status.update", {"text": "between turns"})
    second = _frame("s1", "message.start")["turn_id"]

    assert "turn_id" not in idle and "message_id" not in idle
    assert second != first


def test_duplicate_message_start_stays_in_the_same_turn():
    first = _frame("s1", "message.start")["turn_id"]
    again = _frame("s1", "message.start")["turn_id"]
    assert again == first


def test_session_scoped_and_global_events_carry_no_turn():
    _frame("s1", "message.start")
    for kind in ("session.info", "session.usage", "btw.complete", "background.complete"):
        params = _frame("s1", kind, {})
        assert "turn_id" not in params, kind
        assert params["session_seq"] > 0

    global_frame = srv._event_frame("skin.changed", "", {"skin": "x"})
    event_envelope.stamp(global_frame)
    assert global_frame == {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {"type": "skin.changed", "session_id": "", "payload": {"skin": "x"}},
    }


def test_begin_turn_adopts_pre_emitted_start_but_replaces_a_stale_turn():
    pre = _frame("s1", "message.start")["turn_id"]
    assert event_envelope.begin_turn("s1") == pre  # the prompt that pre-emitted it

    # That turn never completed (wedged thread): the next prompt must not
    # inherit it.
    fresh = event_envelope.begin_turn("s1")
    assert fresh != pre
    assert _frame("s1", "message.delta")["turn_id"] == fresh


def test_close_turn_only_closes_the_named_turn():
    turn = event_envelope.begin_turn("s1")
    event_envelope.close_turn("s1", "some-other-turn")
    assert event_envelope.current_turn_id("s1") == turn
    event_envelope.close_turn("s1", turn)
    assert event_envelope.current_turn_id("s1") is None


def test_evicted_buffer_keeps_numbering_and_reports_truncation(monkeypatch):
    monkeypatch.setattr(event_replay, "_REPLAY_SESSIONS_MAX", 2)
    for _ in range(3):
        _frame("old", "status.update")
    _frame("b", "status.update")
    _frame("c", "status.update")  # evicts "old"'s buffer (least recently active)

    assert event_replay.events_since("old", 1) == []
    assert event_replay.is_truncated("old", 1) is True
    # Numbering continues instead of restarting at 1.
    assert _frame("old", "status.update")["session_seq"] == 4


# ── Turn binding through the real prompt path ──────────────────────────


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


def _turn_session(agent, socket):
    return {
        "agent": agent,
        "session_key": "session-key",  # no state.db row: outcome writes are no-ops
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


def test_prompt_turn_frames_share_one_turn_and_resume_snapshot_names_it(turn_env):
    sid = "p100-turn"
    socket = _Socket()

    def _run(message, stream_callback=None, **kwargs):
        # The snapshot a resuming client would get mid-turn names the turn.
        snapshot = srv._inflight_snapshot(srv._sessions[sid])
        seen_snapshot.append(snapshot)
        if stream_callback is not None:
            stream_callback("hello ")
            stream_callback("world")
        return {"final_response": "hello world"}

    seen_snapshot: list = []
    agent = types.SimpleNamespace(
        session_id="agent-session",
        run_conversation=_run,
        clear_interrupt=lambda: None,
    )
    session = _turn_session(agent, socket)
    srv._sessions[sid] = session
    try:
        # One dispatch path pre-emits message.start before _run_prompt_submit
        # emits its own (the documented double-fire).
        srv._emit("message.start", sid)
        srv._run_prompt_submit("rid", sid, session, "say hello")
        srv._emit("session.info", sid, {"running": False})
    finally:
        srv._sessions.pop(sid, None)

    frames = _params(socket.frames)
    turn_frames = [p for p in frames if p["type"] != "session.info"]
    turn_ids = {p.get("turn_id") for p in turn_frames}
    assert len(turn_ids) == 1 and None not in turn_ids, frames
    (turn_id,) = turn_ids
    assert [p["type"] for p in turn_frames].count("message.start") == 2
    assert turn_frames[-1]["type"] == "message.complete"
    assert all(p["message_id"] == f"{turn_id}:assistant" for p in turn_frames)
    # Settled-session bookkeeping after the turn is not part of it.
    assert all("turn_id" not in p for p in frames if p["type"] == "session.info")
    assert seen_snapshot and seen_snapshot[0]["turn_id"] == turn_id
    assert seen_snapshot[0]["message_id"] == f"{turn_id}:assistant"
    assert event_envelope.current_turn_id(sid) is None
    seqs = [p["session_seq"] for p in frames]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))


# ── Reconnect replay (acceptance: no loss, no duplicates) ──────────────


def test_reconnect_with_since_seq_replays_missed_events_exactly_once(live_session):
    sid, record, first = live_session

    srv._emit("message.start", sid)
    for i in range(3):
        srv._emit("message.delta", sid, {"text": f"a{i}"})

    first.close()  # WS drops mid-turn; the gateway keeps emitting
    for i in range(4):
        srv._emit("message.delta", sid, {"text": f"b{i}"})
    srv._emit("tool.start", sid, {"tool_id": "t1", "name": "terminal"})

    last_seen = max(p["session_seq"] for p in _params(first.frames))
    second = _Socket()
    out = _resume(
        {
            "profile": "ops",
            "session_id": record["session_key"],
            "omit_messages": True,
            "since_seq": last_seen,
            "epoch": event_replay.replay_epoch(),
            "since_session_id": sid,
        },
        second,
    )
    assert "error" not in out, out
    replay = out["result"]["replay"]
    assert replay["reset"] is False
    assert replay["truncated"] is False
    assert replay["session_id"] == sid
    assert replay["epoch"] == event_replay.replay_epoch()

    # Live delivery continues on the new socket.
    srv._emit("message.delta", sid, {"text": "c0"})
    srv._emit("message.complete", sid, {"text": "done", "status": "complete"})

    # What the client applies: everything it saw, the replay, then live —
    # dropping anything at or below its watermark (dedupe by session_seq).
    applied, watermark = [], 0
    for event in _params(first.frames) + replay["events"] + _params(second.frames):
        if event["session_seq"] <= watermark:
            continue
        applied.append(event)
        watermark = event["session_seq"]

    assert [e["session_seq"] for e in applied] == list(
        range(1, event_replay.latest_seq(sid) + 1)
    )
    texts = [(e.get("payload") or {}).get("text") for e in applied if e["type"] == "message.delta"]
    assert texts == ["a0", "a1", "a2", "b0", "b1", "b2", "b3", "c0"]
    assert [e["type"] for e in applied][-1] == "message.complete"
    # The replay holds exactly the gap — nothing already seen, nothing twice.
    assert [e["session_seq"] for e in replay["events"]] == list(
        range(last_seen + 1, last_seen + 6)
    )
    assert len({e["turn_id"] for e in applied}) == 1


def test_resume_without_since_seq_is_unchanged(live_session):
    _sid, record, _first = live_session
    out = _resume(
        {"profile": "ops", "session_id": record["session_key"], "omit_messages": True},
        _Socket(),
    )
    assert "error" not in out, out
    assert "replay" not in out["result"]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"epoch": "an-older-gateway"}, "epoch_changed"),
        ({"since_session_id": "another-runtime-session"}, "session_changed"),
        ({"since_seq": 10_000}, "ahead_of_server"),
        ({"since_seq": "not-a-number"}, "invalid_since_seq"),
    ],
)
def test_foreign_watermark_gets_reset_not_a_silent_empty_replay(live_session, overrides, reason):
    sid, record, _first = live_session
    srv._emit("message.start", sid)
    params = {
        "profile": "ops",
        "session_id": record["session_key"],
        "omit_messages": True,
        "since_seq": 1,
        **overrides,
    }
    replay = _resume(params, _Socket())["result"]["replay"]
    assert replay["reset"] is True
    assert replay["reason"] == reason
    assert replay["events"] == []


def test_gap_beyond_the_ring_is_reported_truncated(live_session, monkeypatch):
    sid, record, first = live_session
    monkeypatch.setattr(event_replay, "_REPLAY_BUFFER_MAX", 8)
    event_replay.reset_replay_state()

    srv._emit("message.start", sid)
    first.close()
    for i in range(20):
        srv._emit("message.delta", sid, {"text": str(i)})

    replay = _resume(
        {
            "profile": "ops",
            "session_id": record["session_key"],
            "omit_messages": True,
            "since_seq": 1,
        },
        _Socket(),
    )["result"]["replay"]
    assert replay["reset"] is False
    assert replay["truncated"] is True
    assert replay["events"][-1]["session_seq"] == event_replay.latest_seq(sid)


def test_events_since_accepts_since_seq_alias(live_session):
    sid, _record, _first = live_session
    for _ in range(3):
        srv._emit("status.update", sid, {"text": "x"})
    out = srv._methods["session.events.since"](1, {"session_id": sid, "since_seq": 1})
    assert [e["session_seq"] for e in out["result"]["events"]] == [2, 3]
