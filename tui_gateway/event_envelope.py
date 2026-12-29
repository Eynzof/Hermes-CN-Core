"""Turn identity for gateway session events (CN fork P-100).

Every session-scoped event frame that leaves the gateway through
``server.write_json`` is stamped here, then numbered by
:mod:`tui_gateway.event_replay` (``seq``, alias ``session_seq``).

At ``params`` level, next to ``type`` / ``session_id`` / ``seq``:

``turn_id``
    The agent turn the event belongs to. Present only while a turn is open
    and only on turn-scoped event types (see :data:`_SESSION_SCOPED_PREFIXES`).
``message_id``
    The UI message the event updates: the turn's assistant reply,
    ``<turn_id>:assistant``. Persisted rows of the same turn use the same
    namespace (``<turn_id>:user`` for the prompt), see
    ``hermes_state_turns.tag_turn_messages``.
``client_message_id``
    The id the client generated for the prompt that opened the turn
    (``prompt.submit`` ``client_message_id``), echoed verbatim.

Inside ``payload`` of the reply frames, exactly as upstream
``tui_gateway/stream_segments.py`` stamps them: ``message.start`` carries
``turn_id``; ``message.delta`` carries ``turn_id`` + ``segment`` (interim seals
before it) + ``offset`` (UTF-16 code units of that segment already sent);
``message.interim`` carries the ``turn_id`` + ``segment`` it seals. A stamped
payload is a copy; the caller's dict is never mutated.

Turn boundaries come from the event stream itself, so every emitter is
covered without threading an id through it: ``prompt.submit`` /
``_run_prompt_submit`` bind a turn (:func:`begin_turn`), a ``message.start``
with no bound turn opens one (later starts inside the same turn reuse it, so
the pre-emitted duplicate starts are harmless), and ``message.complete``
closes it. The turn thread also closes it on every exit path
(:func:`close_turn`), so a turn that never reached a ``message.complete``
(watchdog, emit failure) cannot leak its id into the next one.

Session-less global frames (``skin.changed``) are never stamped.
"""

from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from typing import Any

from hermes_state_turns import assistant_message_id, user_message_id
from tui_gateway import event_replay

# Version of the CN event contract above, announced in gateway.ready as
# ``cn_event_protocol``. Bump when a field's meaning changes.
CN_EVENT_PROTOCOL = 1

# Event families that describe the session or a side channel, never the
# running turn: session bookkeeping, /background and /btw answers (they run
# beside the turn), voice/wake/pet/skin/notification side channels.
_SESSION_SCOPED_PREFIXES = (
    "session.",
    "background.",
    "btw.",
    "skin.",
    "voice.",
    "wake.",
    "pet.",
    "notification.",
    "preview.restart.",
)

_OPEN_TURNS_MAX = 1024

_lock = threading.Lock()
# sid -> {"turn_id", "bound", "client_message_id", "segment", "offset"}.
# Only open turns are kept. "bound" is set once a prompt adopted the turn for
# its inflight record; an unbound open turn was opened by a pre-emitted
# message.start and belongs to the prompt that is about to start.
_open_turns: OrderedDict[str, dict] = OrderedDict()


def new_turn_id() -> str:
    # Same shape as upstream stream_segments.TurnSegments.turn_id.
    return uuid.uuid4().hex


def is_turn_scoped(event_type: str) -> bool:
    return bool(event_type) and not event_type.startswith(_SESSION_SCOPED_PREFIXES)


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _remember(sid: str, turn_id: str, *, bound: bool, client_message_id: str | None = None) -> dict:
    state = {
        "turn_id": turn_id,
        "bound": bound,
        "client_message_id": client_message_id,
        "segment": 0,
        "offset": 0,
    }
    _open_turns[sid] = state
    _open_turns.move_to_end(sid)
    while len(_open_turns) > _OPEN_TURNS_MAX:
        _open_turns.popitem(last=False)
    return state


def current_turn_id(sid: str) -> str | None:
    """The open turn of ``sid``, or None when the session is idle."""
    if not sid:
        return None
    with _lock:
        state = _open_turns.get(sid)
        return state["turn_id"] if state else None


def begin_turn(sid: str, client_message_id: str | None = None) -> str:
    """Bind a turn for a prompt that is starting now and return its id.

    Adopts the turn a pre-emitted ``message.start`` opened for this prompt.
    A turn that is already bound belongs to an earlier prompt that never
    closed (wedged thread, lost terminal frame): it is replaced, never shared.
    """
    with _lock:
        state = _open_turns.get(sid)
        if state is not None and not state["bound"]:
            state["bound"] = True
            if client_message_id:
                state["client_message_id"] = client_message_id
            _open_turns.move_to_end(sid)
            return state["turn_id"]
        return _remember(sid, new_turn_id(), bound=True, client_message_id=client_message_id)["turn_id"]


def resume_turn(sid: str, turn_id: str, client_message_id: str | None = None) -> None:
    """Keep ``turn_id`` open for a prompt that continues it (bound earlier)."""
    if not sid or not turn_id:
        return
    with _lock:
        state = _open_turns.get(sid)
        if state is not None and state["turn_id"] == turn_id:
            state["bound"] = True
            if client_message_id:
                state["client_message_id"] = client_message_id
            _open_turns.move_to_end(sid)
            return
        _remember(sid, turn_id, bound=True, client_message_id=client_message_id)


def close_turn(sid: str, turn_id: str | None = None) -> None:
    """Close the open turn of ``sid`` (only if it is ``turn_id`` when given)."""
    if not sid:
        return
    with _lock:
        state = _open_turns.get(sid)
        if state is None:
            return
        if turn_id and state["turn_id"] != turn_id:
            return
        _open_turns.pop(sid, None)


def _stamp_reply_payload(state: dict | None, turn_id: str, event_type: str, payload: Any) -> Any:
    """Upstream stream_segments identity for message.start / delta / interim."""
    if event_type == "message.start":
        return {**(payload if isinstance(payload, dict) else {}), "turn_id": turn_id}
    if not isinstance(payload, dict) or state is None:
        return payload
    if event_type == "message.delta" and isinstance(payload.get("text"), str):
        stamped = {**payload, "turn_id": turn_id, "segment": state["segment"], "offset": state["offset"]}
        state["offset"] += _utf16_len(payload["text"])
        return stamped
    if event_type == "message.interim":
        stamped = {**payload, "turn_id": turn_id, "segment": state["segment"]}
        state["segment"] += 1
        state["offset"] = 0
        return stamped
    return payload


def stamp(obj: dict) -> None:
    """Stamp one outgoing frame in place: turn identity, then seq."""
    if obj.get("method") != "event":
        return
    params = obj.get("params")
    if not isinstance(params, dict):
        return
    sid = params.get("session_id") or ""
    if not sid:
        # Global broadcasts stay byte-identical (no seq, no turn).
        return
    event_type = str(params.get("type") or "")
    # One lock around turn state AND seq assignment: a message.complete that
    # closes turn A and a message.start that opens turn B are numbered in the
    # same order their turn ids were decided.
    with _lock:
        if is_turn_scoped(event_type):
            turn_id = params.get("turn_id")
            state = _open_turns.get(sid)
            # v0.23.6 merge: upstream ``stream_segments`` already stamped the reply payload with
            # the prompt turn's id beneath ``_emit``. That id is authoritative: adopt it so the
            # params-level ``turn_id`` / ``message_id`` and the payload never disagree.
            payload_now = params.get("payload")
            upstream_turn = payload_now.get("turn_id") if isinstance(payload_now, dict) else None
            if upstream_turn and event_type.startswith("message."):
                if state is None or state["turn_id"] != upstream_turn:
                    keep_cmid = state.get("client_message_id") if state is not None else None
                    keep_bound = bool(state["bound"]) if state is not None else False
                    state = _remember(sid, upstream_turn, bound=keep_bound, client_message_id=keep_cmid)
                turn_id = turn_id or upstream_turn
            if not turn_id and state is not None:
                turn_id = state["turn_id"]
            if not turn_id and event_type == "message.start":
                state = _remember(sid, new_turn_id(), bound=False)
                turn_id = state["turn_id"]
            if turn_id:
                own = state if state is not None and state["turn_id"] == turn_id else None
                params["turn_id"] = turn_id
                params.setdefault("message_id", assistant_message_id(turn_id))
                if own is not None and own.get("client_message_id"):
                    params.setdefault("client_message_id", own["client_message_id"])
                if event_type.startswith("message.") and not upstream_turn:
                    payload = params.get("payload")
                    stamped = _stamp_reply_payload(own, turn_id, event_type, payload)
                    if stamped is not payload:
                        params["payload"] = stamped
                if event_type == "message.complete" and own is not None:
                    _open_turns.pop(sid, None)
        event_replay._stamp_event(obj)


def reset_turn_state() -> None:
    """Test hook."""
    with _lock:
        _open_turns.clear()


def activity_frame(payload: dict) -> dict:
    """A sidebar notice has no session_id. Desktop routes that field to a single pane."""
    from tui_gateway.contracts.registry import check_payload
    check_payload("sessions.activity", payload)
    return {"jsonrpc": "2.0", "method": "event", "params": {"type": "sessions.activity", "payload": payload}}
