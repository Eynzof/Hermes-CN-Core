"""P-088: a model switch followed by context compaction must leave the live
transcript chronological — ids and timestamps agree.

Real-device report (Enzo-Win, runtime cn.25, session 20261205_010907_949cb5):
Desktop applied the selected model to a brand-new session before the first
prompt. That wrote a ``[System: The active model …]`` marker into the empty
in-memory history; the first user ask landed right after it, and
``repair_message_sequence`` merged the two into ONE durable dict (marker text
+ ask, ``display_kind="model_switch"``, no timestamp). Compaction protected
that dict as the head and re-inserted it with the compaction wall-clock time,
the summary also got "now", and every carried-forward copy kept its old
timestamp — so the live rows read 01:15 → 01:09 … → 01:15 → 01:09 … by id,
Desktop (which sorts a turn by ``createdAt``) showed them scrambled, and the
marker text was replayed to the model on every turn.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.agent_runtime_helpers import (
    drop_thinking_only_and_merge_users,
    repair_message_sequence,
)
from agent.context_compressor import ContextCompressor
from persistence.conversation.messages import NewMessage
from persistence.sqlite.conversation._store.messages import _interior_missing_timestamps, archive_and_compact
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session
from tui_gateway.server import (
    _MODEL_SWITCH_MARKER_PREFIX,
    _append_model_switch_marker,
    _is_model_switch_marker,
)

SID = "sess-order"
T0 = 1_796_404_147.0  # 2026-12-05 01:09:07 local on the report machine


# [CN-fork] P-088 on v0.23.6: the legacy ``hermes_state.SessionDB`` is gone; the same scenarios run
# through the storage interface (``open_persistence``) and the SQLite backend's compaction commit.
@pytest.fixture()
def db(tmp_path):
    d = open_persistence(profile_scope(home=tmp_path))
    seed_session(d, SID, "desktop")
    yield d
    d.close()


def _rows(db) -> list:
    return [r for r in transcript_rows(db, SID) if r.get("active", 1)]


def _persist(db, history: list, msg: dict) -> dict:
    """Append to the in-memory history and the DB, like the agent flush."""
    history.append(msg)
    db.messages.append(SID, NewMessage(
        role=msg["role"],
        content=msg.get("content"),
        tool_calls=tuple(msg.get("tool_calls") or ()),
        tool_call_id=msg.get("tool_call_id"),
        timestamp=msg.get("timestamp"),
        display_kind=msg.get("display_kind"),
    ))
    return msg


def _turn(db, history, idx: int, ts: float) -> float:
    """One user ask + assistant tool call + tool result + assistant answer."""
    call_id = f"call_{idx}"
    _persist(db, history, {"role": "user", "content": f"q{idx} " + "u" * 400, "timestamp": ts})
    _persist(db, history, {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": "terminal", "arguments": '{"command": "ls"}'},
        }],
        "timestamp": ts + 1,
    })
    _persist(db, history, {
        "role": "tool",
        "tool_call_id": call_id,
        "content": f"out{idx} " + "x" * 3000,
        "timestamp": ts + 2,
    })
    _persist(db, history, {"role": "assistant", "content": f"a{idx} " + "y" * 400, "timestamp": ts + 3})
    return ts + 10


def _session(db, history) -> dict:
    return {
        "session_key": SID,
        "history": history,
        "history_lock": threading.Lock(),
        "agent": SimpleNamespace(_session_db=db),
    }


def _compact(db, messages: list) -> list:
    """Run the real compressor (summary call fails → static fallback summary)
    and commit through archive_and_compact, then return the live rows."""
    repair_message_sequence(SimpleNamespace(), messages)
    with patch("agent.context_compressor.get_model_context_length", return_value=100000):
        compressor = ContextCompressor(
            model="test/model",
            threshold_percent=0.85,
            protect_first_n=3,
            protect_last_n=6,
            quiet_mode=True,
        )
        _ = compressor.context_length
    with patch("agent.context_compressor.call_llm", side_effect=RuntimeError("no provider")):
        compacted = compressor.compress(list(messages))
    assert len(compacted) < len(messages)
    archive_and_compact(raw_holder(db), SID, compacted)
    return _rows(db)


def _assert_chronological(rows: list) -> None:
    ids = [r["id"] for r in rows]
    assert ids == sorted(ids)
    stamps = [r["timestamp"] for r in rows]
    inversions = [
        (rows[i - 1]["id"], rows[i]["id"])
        for i in range(1, len(rows))
        if stamps[i] <= stamps[i - 1]
    ]
    assert not inversions, f"live rows out of time order: {inversions}"


# ── the marker is only written for a real pivot ──────────────────────────


def test_switch_before_first_reply_writes_no_marker(db):
    history: list = []
    _append_model_switch_marker(
        _session(db, history),
        model="qwen3.8-flash",
        provider="custom:192-168-50-2-18080",
        base_url="http://192.168.50.2:18080/v1",
        previous_model="glm-5.4",
        previous_base_url="https://open.bigmodel.cn/api/coding/paas/v4",
    )
    assert history == []
    assert _rows(db) == []


def test_provider_relabel_of_same_model_writes_no_marker(db):
    """Desktop's apply step turned provider ``custom`` into
    ``custom:192-168-50-2-18080`` for the very same model and endpoint."""
    history: list = []
    _turn(db, history, 1, T0)
    _append_model_switch_marker(
        _session(db, history),
        model="qwen3.8-flash",
        provider="custom:192-168-50-2-18080",
        base_url="http://192.168.50.2:18080/v1/",
        previous_model="qwen3.8-flash",
        previous_base_url="http://192.168.50.2:18080/v1",
    )
    assert not any(_is_model_switch_marker(h) for h in history)


def test_real_switch_marker_carries_switch_time(db):
    history: list = []
    _turn(db, history, 1, T0)
    _append_model_switch_marker(
        _session(db, history),
        model="qwen3.8-flash",
        provider="custom",
        previous_model="glm-5.4",
    )
    marker = history[-1]
    assert _is_model_switch_marker(marker)
    assert marker["display_kind"] == "model_switch"
    assert marker["timestamp"] > T0
    row = _rows(db)[-1]
    assert row["display_kind"] == "model_switch"
    assert row["timestamp"] == pytest.approx(marker["timestamp"])


# ── the alternation repair keeps the marker its own message ──────────────


@pytest.mark.parametrize("marker_first", [True, False])
def test_repair_does_not_fuse_marker_with_user_ask(marker_first):
    marker = {
        "role": "user",
        "content": f"{_MODEL_SWITCH_MARKER_PREFIX}m via provider p.]",
        "display_kind": "model_switch",
        "timestamp": T0 + 5,
    }
    ask = {"role": "user", "content": "帮我检查一下", "timestamp": T0 + 6}
    pair = [marker, ask] if marker_first else [ask, marker]
    messages = [{"role": "assistant", "content": "earlier"}, *pair]

    repair_message_sequence(SimpleNamespace(), messages)

    assert messages[1:] == pair
    assert messages[1] is pair[0] and messages[2] is pair[1]
    assert ask["content"] == "帮我检查一下"
    assert "display_kind" not in ask
    # The provider still gets strict alternation from the per-call copy.
    wire = drop_thinking_only_and_merge_users([dict(m) for m in messages])
    assert [m["role"] for m in wire] == ["assistant", "user"]
    assert "帮我检查一下" in wire[1]["content"]


def test_repair_still_merges_plain_consecutive_user_messages():
    first = {"role": "user", "content": "a"}
    messages = [first, {"role": "user", "content": "b"}]
    assert repair_message_sequence(SimpleNamespace(), messages) == 1
    assert messages == [first] and first["content"] == "a\n\nb"


# ── rewrite timestamps ───────────────────────────────────────────────────


def test_rewrite_timestamps_fill_gaps_between_neighbours():
    msgs = [
        {"role": "user", "content": "lead"},  # no ts, before first stamped row
        {"role": "user", "content": "h", "timestamp": 100.0},
        {"role": "assistant", "content": "summary"},  # no ts, mid-list
        {"role": "user", "content": "t", "timestamp": 200.0},
        {"role": "assistant", "content": "new"},  # no ts, trailing
    ]
    # v0.23.6 store: rows with their own timestamp keep it; a leading or interior row without one is
    # placed between its neighbours; a trailing run keeps the upstream "now" stamping (not returned).
    out = _interior_missing_timestamps(msgs)
    assert set(out) == {0, 2}
    assert out[0] < 100.0 < out[2] < 200.0


# ── end to end: switch, compaction, live transcript order ────────────────


def test_switch_then_compaction_keeps_live_rows_chronological(db):
    history: list = []
    ts = T0
    for idx in range(1, 7):
        ts = _turn(db, history, idx, ts)
    session = _session(db, history)
    with patch("tui_gateway.server.time.time", return_value=ts):
        _append_model_switch_marker(
            session, model="qwen3.8-flash", provider="custom", previous_model="glm-5.4"
        )
    ts = _turn(db, history, 7, ts + 5)

    rows = _compact(db, history)

    _assert_chronological(rows)
    summary_rows = [r for r in rows if "CONTEXT COMPACTION" in (r["content"] or "")]
    assert len(summary_rows) == 1
    contents = [r["content"] or "" for r in rows]
    markers = [i for i, c in enumerate(contents) if c.startswith(_MODEL_SWITCH_MARKER_PREFIX)]
    q7 = next(i for i, c in enumerate(contents) if c.startswith("q7 "))
    # The marker survives as its own row right where the switch happened:
    # after the last pre-switch answer, before the first post-switch ask.
    assert markers == [q7 - 1]
    assert contents[q7 - 2].startswith("a6 ")
    assert contents[markers[0]].rstrip().endswith("is active.]")


def test_legacy_marker_at_head_without_timestamp_is_not_restamped(db):
    """The exact pre-fix shape: a timestamp-less marker dict in front of the
    first ask (switch applied to an empty session) is no longer fused with the
    ask and no longer jumps to the compaction time."""
    history: list = [{
        "role": "user",
        "content": f"{_MODEL_SWITCH_MARKER_PREFIX}qwen3.8-flash via provider custom.]",
        "display_kind": "model_switch",
    }]
    ts = T0
    for idx in range(1, 8):
        ts = _turn(db, history, idx, ts)

    rows = _compact(db, history)

    _assert_chronological(rows)
    first_ask = next(r for r in rows if r["role"] == "user" and (r["content"] or "").startswith("q1 "))
    assert first_ask["display_kind"] is None
    assert first_ask["timestamp"] == pytest.approx(T0)
    assert rows[0]["timestamp"] < T0


# ── display heal for rows written before the fix ─────────────────────────


def test_display_normalize_recovers_ask_from_fused_legacy_row():
    from hermes_cli.web_server import _normalize_message_content

    marker = (
        f"{_MODEL_SWITCH_MARKER_PREFIX}qwen3.8-flash via provider custom:192-168-50-2-18080. "
        "From this point forward, use this runtime metadata when answering "
        "questions about what model/provider is active.]"
    )
    ask = "[Hermes UI Workspace]\nworkspace=C:\\ciduo\n[/Hermes UI Workspace]\n\n帮我检查一下"
    assert _normalize_message_content(marker) is None
    assert _normalize_message_content(f"{marker}\n\n{ask}") == ask
