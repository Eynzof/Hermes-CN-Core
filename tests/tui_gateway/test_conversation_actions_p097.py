"""P-097: conversation actions — regenerate, edit & resend, fork at N, undo N."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from persistence.conversation.messages import ConversationRequest
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway import server

# [CN-fork] P-097 on v0.23.6: the store is upstream's persistence (``hermes_state.SessionDB`` is a
# deprecated shim the tui_gateway store helpers no longer accept).


@pytest.fixture()
def durable_session(tmp_path):
    old_db = server._db
    db = open_persistence(profile_scope(home=tmp_path))
    installed: list[str] = []

    def install(history: list[dict], **extra):
        sid = f"convact-sid-{len(installed)}"
        key = f"convact-key-{len(installed)}"
        installed.append(sid)
        seed_session(db, key, "tui")
        seed_messages(db, key, *history)
        durable = conversation(db, key, ConversationRequest(include_row_ids=True))
        agent = SimpleNamespace(
            _session_messages=list(durable),
            _last_flushed_db_idx=len(durable),
            _db_flush_scan_prefix=list(durable),
        )
        session = {
            "agent": agent,
            "attached_images": [],
            "history": list(durable),
            "history_lock": threading.Lock(),
            "history_version": 0,
            "running": False,
            "session_key": key,
            **extra,
        }
        server._sessions[sid] = session
        return sid, key, session

    server._db = db
    yield db, install
    for sid in installed:
        server._sessions.pop(sid, None)
    server._db = old_db
    db.close()


def _call(name: str, params: dict) -> dict:
    return server._methods[name]("rid", params)


def _contents(db, key: str) -> list:
    return [m.get("content") for m in conversation(db, key)]


TOOL_TURN = [
    {"role": "user", "content": "first ask"},
    {"role": "assistant", "content": "first answer"},
    {"role": "user", "content": "second ask"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
        ],
    },
    {"role": "tool", "content": "tool output", "tool_call_id": "c1"},
    {"role": "assistant", "content": "second answer"},
]


@pytest.fixture()
def submits(monkeypatch):
    calls: list[dict] = []

    def fake_submit(rid, params):
        calls.append(dict(params))
        return {"jsonrpc": "2.0", "id": rid, "result": {"status": "streaming"}}

    monkeypatch.setitem(server._methods, "prompt.submit", fake_submit)
    return calls


# ── session.undo ────────────────────────────────────────────────────────


def test_undo_default_is_backward_compatible_and_returns_text(durable_session):
    db, install = durable_session
    sid, key, _ = install(TOOL_TURN)
    r = _call("session.undo", {"session_id": sid})["result"]
    assert r["removed"] == 4
    assert r["turns"] == 1
    assert r["text"] == "second ask"
    assert _contents(db, key) == ["first ask", "first answer"]


def test_undo_n_turns(durable_session):
    db, install = durable_session
    sid, key, session = install(TOOL_TURN)
    r = _call("session.undo", {"session_id": sid, "turns": 2})["result"]
    assert r["removed"] == 6
    assert r["text"] == "first ask"
    assert _contents(db, key) == []
    assert session["history"] == []


def test_undo_refuses_more_turns_than_the_segment_holds(durable_session):
    db, install = durable_session
    sid, key, _ = install(TOOL_TURN)
    r = _call("session.undo", {"session_id": sid, "turns": 3})
    assert r["error"]["code"] == 4018
    assert r["error"]["data"] == {"undoable_turns": 2}
    assert len(_contents(db, key)) == 6
    for bad in (0, -1, True, "2"):
        assert _call("session.undo", {"session_id": sid, "turns": bad})["error"]["code"] == 4004


# ── session.regenerate ──────────────────────────────────────────────────


def test_regenerate_drops_last_exchange_including_tools_and_resubmits(durable_session, submits):
    db, install = durable_session
    sid, key, session = install(TOOL_TURN)
    r = _call("session.regenerate", {"session_id": sid})["result"]
    assert r["regenerated"] is True
    assert r["text"] == "second ask"
    assert r["removed"] == 4
    assert r["status"] == "streaming"
    assert submits == [{"session_id": sid, "text": "second ask"}]
    assert _contents(db, key) == ["first ask", "first answer"]
    assert [m["content"] for m in session["history"]] == ["first ask", "first answer"]


def test_regenerate_refuses_media_turn_without_touching_history(durable_session, submits):
    db, install = durable_session
    sid, key, _ = install(
        [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:x"}}]},
            {"role": "assistant", "content": "a picture"},
        ]
    )
    r = _call("session.regenerate", {"session_id": sid})
    assert r["error"]["code"] == 4018
    assert submits == []
    assert len(_contents(db, key)) == 2


def test_regenerate_refuses_while_running_or_with_pending_attachments(durable_session, submits):
    _db, install = durable_session
    sid, _key, session = install(TOOL_TURN)
    session["running"] = True
    assert _call("session.regenerate", {"session_id": sid})["error"]["code"] == 4009
    session["running"] = False
    session["attached_images"] = ["/tmp/x.png"]
    assert _call("session.regenerate", {"session_id": sid})["error"]["code"] == 4018
    assert submits == []


def test_regenerate_hands_text_back_when_submit_fails(durable_session, monkeypatch):
    _db, install = durable_session
    sid, _key, _ = install(TOOL_TURN)
    monkeypatch.setitem(
        server._methods,
        "prompt.submit",
        lambda rid, params: {"jsonrpc": "2.0", "id": rid, "error": {"code": 4090, "message": "limit"}},
    )
    r = _call("session.regenerate", {"session_id": sid})
    assert r["error"]["code"] == 4090
    assert r["error"]["data"] == {"rewound": True, "removed": 4, "text": "second ask"}


def test_regenerate_with_no_history(durable_session, submits):
    _db, install = durable_session
    sid, _key, _ = install([])
    assert _call("session.regenerate", {"session_id": sid})["error"]["code"] == 4018


# ── session.edit ────────────────────────────────────────────────────────


def test_edit_routes_through_confirmed_truncation(durable_session, submits):
    _db, install = durable_session
    sid, _key, session = install(TOOL_TURN)
    row = next(m["_row_id"] for m in session["history"] if m.get("content") == "second ask")
    r = _call("session.edit", {"session_id": sid, "row_id": row, "text": "second ask, edited"})["result"]
    assert r["edited"] is True and "original" not in r
    assert submits == [
        {
            "session_id": sid,
            "text": "second ask, edited",
            "truncate_before_row_id": row,
            "confirm_truncate": True,
        }
    ]


def test_edit_keep_original_branches_first_then_closes_it(durable_session, submits, monkeypatch):
    _db, install = durable_session
    sid, _key, _ = install(TOOL_TURN)
    order: list[str] = []

    def fake_branch(rid, params):
        order.append("branch")
        assert params["session_id"] == sid
        return {"result": {"session_id": "b1", "stored_session_id": "k-b1", "title": "t (branch)", "message_count": 4}}

    def fake_close(rid, params):
        order.append(f"close:{params['session_id']}")
        return {"result": {"closed": True}}

    monkeypatch.setitem(server._methods, "session.branch", fake_branch)
    monkeypatch.setitem(server._methods, "session.close", fake_close)
    r = _call("session.edit", {"session_id": sid, "row_id": 3, "text": "x", "keep_original": True})["result"]
    assert order == ["branch", "close:b1"]
    assert r["original"] == {"stored_session_id": "k-b1", "title": "t (branch)", "message_count": 4}
    assert submits[0]["truncate_before_row_id"] == 3


def test_edit_validates_params(durable_session, submits):
    _db, install = durable_session
    sid, _key, session = install(TOOL_TURN)
    assert _call("session.edit", {"session_id": sid, "row_id": "3", "text": "x"})["error"]["code"] == 4004
    assert _call("session.edit", {"session_id": sid, "row_id": True, "text": "x"})["error"]["code"] == 4004
    assert _call("session.edit", {"session_id": sid, "row_id": 3, "text": "  "})["error"]["code"] == 4004
    session["running"] = True
    assert _call("session.edit", {"session_id": sid, "row_id": 3, "text": "x"})["error"]["code"] == 4009
    assert submits == []


def test_edit_against_real_prompt_submit_refuses_unknown_row(durable_session):
    """End-to-end through the real truncation path: a stale row id fails closed."""
    db, install = durable_session
    sid, key, _ = install(TOOL_TURN)
    r = _call("session.edit", {"session_id": sid, "row_id": 999_999, "text": "x"})
    assert r["error"]["code"] in {4018, 4090}
    assert len(_contents(db, key)) == 6


# ── session.branch at N ─────────────────────────────────────────────────


def _rows(*items):
    return [dict(m, _row_id=i + 1) for i, m in enumerate(items)]


VISIBLE = _rows(
    {"role": "user", "content": "q1"},
    {"role": "assistant", "content": "a1"},
    {"role": "user", "content": "[model switch]", "display_kind": "model_switch"},
    {"role": "assistant", "content": "a1 more"},
    {"role": "user", "content": "q2"},
    {"role": "assistant", "content": "a2"},
)


def test_branch_cut_before_user_row():
    assert server._branch_cut_index(VISIBLE, 5, through=False) == 4
    assert server._branch_cut_index(VISIBLE, 1, through=False) == 0
    # Not a user ask (assistant row / timeline marker) → refuse.
    assert server._branch_cut_index(VISIBLE, 2, through=False) is None
    assert server._branch_cut_index(VISIBLE, 3, through=False) is None


def test_branch_cut_through_keeps_rest_of_exchange():
    # Through the first ask: keeps a1, the marker and a1 more, stops before q2.
    assert server._branch_cut_index(VISIBLE, 1, through=True) == 4
    assert server._branch_cut_index(VISIBLE, 2, through=True) == 4
    assert server._branch_cut_index(VISIBLE, 6, through=True) == 6
    assert server._branch_cut_index(VISIBLE, 42, through=True) is None


def test_branch_rejects_conflicting_or_bad_addresses(durable_session):
    _db, install = durable_session
    sid, _key, _ = install(TOOL_TURN)
    for params in (
        {"before_row_id": 1, "through_row_id": 2},
        {"before_row_id": 1, "count": 2},
        {"through_row_id": "2"},
        {"before_row_id": True},
    ):
        r = _call("session.branch", {"session_id": sid, **params})
        assert r["error"]["code"] == 4004, params
    r = _call("session.branch", {"session_id": sid, "before_row_id": 999})
    assert r["error"]["code"] == 4018
    first = _call("session.branch", {"session_id": sid, "before_row_id": 1})
    assert first["error"]["code"] == 4008


def _patch_branch_agent(monkeypatch, tmp_path):
    class FakeAgent:
        model = "test-model"
        session_id = None

    monkeypatch.setattr(server, "_claim_active_session_slot", lambda *a, **k: (None, None))
    monkeypatch.setattr(server, "_make_agent", lambda *a, **k: FakeAgent())
    monkeypatch.setattr(server, "_set_session_context", lambda *a, **k: {})
    monkeypatch.setattr(server, "_clear_session_context", lambda *a, **k: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_session_cwd", lambda _s: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda *a, **k: None)
    monkeypatch.setattr(server, "_attach_worker", lambda *a, **k: None)


@pytest.mark.parametrize(
    ("param", "expected"),
    [
        ("before_row_id", ["first ask", "first answer"]),
        ("through_row_id", ["first ask", "first answer"]),
    ],
)
def test_branch_at_row_copies_prefix_and_leaves_parent_untouched(
    durable_session, monkeypatch, tmp_path, param, expected
):
    db, install = durable_session
    sid, key, session = install(TOOL_TURN, cols=80, source="tui", cwd=str(tmp_path))
    _patch_branch_agent(monkeypatch, tmp_path)
    rows = {m.get("content"): m["_row_id"] for m in session["history"]}
    target = rows["second ask"] if param == "before_row_id" else rows["first ask"]
    created: list[str] = []
    try:
        r = _call("session.branch", {"session_id": sid, param: target})
        assert "result" in r, r
        created.append(r["result"]["session_id"])
        assert [m["text"] for m in r["result"]["messages"]] == expected
        assert _contents(db, r["result"]["stored_session_id"]) == expected
        # The parent keeps all six rows.
        assert len(_contents(db, key)) == 6
    finally:
        for new_sid in created:
            server._sessions.pop(new_sid, None)


def test_branch_through_last_row_copies_everything_visible(durable_session, monkeypatch, tmp_path):
    _db, install = durable_session
    sid, _key, session = install(TOOL_TURN, cols=80, source="tui", cwd=str(tmp_path))
    _patch_branch_agent(monkeypatch, tmp_path)
    last = session["history"][-1]["_row_id"]
    r = _call("session.branch", {"session_id": sid, "through_row_id": last})
    try:
        assert [m["text"] for m in r["result"]["messages"]] == [
            "first ask", "first answer", "second ask", "second answer",
        ]
    finally:
        server._sessions.pop(r.get("result", {}).get("session_id", ""), None)
