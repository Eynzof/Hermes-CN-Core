"""Regression tests for P-195: strip [Hermes UI Workspace] blocks from session previews.

Covers:
- tui_gateway/methods_profiles.py:_latest_message_preview (canonical_session and last_session)
- tui_gateway/session_registry.py:_session_live_item (live history, queued, and inflight previews)
- persistence/sqlite/conversation/sessions.py:roster_sessions (canonical gateway Bot roster)
- persistence/sqlite/conversation/sessions.py:list_sessions (_sql_preview_raw + _shape_preview)
"""

from __future__ import annotations

import pytest

import tui_gateway.server as srv
from agent.image_routing import build_native_content_parts
from gateway.session_group_controls import _read_bot_sessions
from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
from persistence_assembly import open_persistence, profile_scope
from session_rules.previews import format_message_preview
from session_rules.turns import _durable_content
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway.methods_profiles import _latest_message_preview


WORKSPACE_HEADER = (
    "[Hermes UI Workspace]\n"
    "workspace=/workspace/projects/demo-workspace-with-a-very-long-directory-name\n"
    "instruction=Use this workspace as the working directory for file operations.\n"
    "Keep relative paths rooted here.\n"
    "[/Hermes UI Workspace]"
)


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "profiles" / "archivist").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _add_session(db, sid, *, source="gui", title="", ts=1000, messages, hidden=False):
    seed_session(db, sid, source)
    seed_messages(db, sid, *messages)

    def stamp(conn):
        conn.execute(
            "UPDATE sessions SET title = ?, started_at = ?, last_activity_at = ? WHERE id = ?",
            (title, ts, ts, sid),
        )

    raw_holder(db)._execute_write(stamp)
    if hidden:
        db.sessions.set_hidden(sid, True)


def _profiles_list():
    envelope = srv._methods["profiles.list"](1, {})
    assert "result" in envelope, envelope
    return envelope["result"]["profiles"]


def _profile_row(profiles, name):
    return next(p for p in profiles if p["name"] == name)


def test_profiles_list_strips_multiline_ui_workspace_block_before_truncation(profile_home):
    db = open_persistence(profile_scope(home=profile_home / "profiles" / "archivist"))
    long_reply = "A" * 95
    try:
        _add_session(
            db,
            "bot-forever",
            title="Bot Chat",
            ts=1000,
            hidden=True,
            messages=[
                {"role": "user", "content": f"  \r\n{WORKSPACE_HEADER.replace(chr(10), chr(13) + chr(10))}\r\n\r\nZaima  ", "timestamp": 1000},
            ],
        )
        _add_session(
            db,
            "regular-chat",
            title="Regular",
            ts=2000,
            messages=[
                {"role": "user", "content": f"{WORKSPACE_HEADER}\n\n{long_reply}", "timestamp": 2000},
            ],
        )
    finally:
        db.close()

    row = _profile_row(_profiles_list(), "archivist")
    assert row["canonical_session"]["preview"] == "Zaima"
    assert row["last_session"]["preview"] == ("A" * 80) + "..."


def test_profiles_list_strips_multiple_workspace_blocks_and_handles_workspace_only_fallback(profile_home):
    db = open_persistence(profile_scope(home=profile_home / "profiles" / "archivist"))
    try:
        _add_session(
            db,
            "bot-only-ws",
            title="Bot Chat",
            ts=1000,
            hidden=True,
            messages=[
                {"role": "user", "content": f"{WORKSPACE_HEADER}\n   \n", "timestamp": 1000},
            ],
        )
        _add_session(
            db,
            "multi-ws-chat",
            title="Multi",
            ts=2000,
            messages=[
                {"role": "user", "content": f"{WORKSPACE_HEADER}\n\nFirst real ask", "timestamp": 2000},
                {"role": "user", "content": f"{WORKSPACE_HEADER}\n\n   ", "timestamp": 2001},
            ],
        )
    finally:
        db.close()

    row = _profile_row(_profiles_list(), "archivist")
    # Latest message in canonical session is workspace-only -> clean empty string (never leaks header).
    assert row["canonical_session"]["preview"] == ""
    # Latest message in regular chat is workspace-only -> falls back to entry.preview (stripped first ask).
    assert row["last_session"]["preview"] == "First real ask"


def test_canonical_gateway_roster_and_session_list_strip_ui_workspace_blocks(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        _add_session(
            store,
            "canonical-1",
            source="gui",
            title="Bot Chat",
            ts=1000,
            hidden=True,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"{WORKSPACE_HEADER}\n\n"
                        "第一段内容\n\n"
                        "[Hermes UI Workspace]\nworkspace=/other\n[/Hermes UI Workspace]\n\n"
                        "第二段内容"
                    ),
                    "timestamp": 1000,
                },
            ],
        )
        _add_session(
            store,
            "listed-1",
            source="gui",
            title="",
            ts=2000,
            messages=[
                {"role": "user", "content": f"{WORKSPACE_HEADER}\n\n在吗在吗", "timestamp": 2000},
            ],
        )

        # Canonical gateway roster reader (_read_bot_sessions)
        raw_holder(store)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET chat_id = 'local-test', user_id = 'uid:owner' WHERE id IN ('canonical-1', 'listed-1')"
            )
        )
        roster = _read_bot_sessions(store, "uid:owner", False)
        assert roster["canonical_session"]["preview"] == "第一段内容 第二段内容"
        assert roster["last_session"]["preview"] == "在吗在吗"

        # Session list preview (_sql_preview_raw + _shape_preview)
        entries = store.sessions.list_sessions(
            SessionQuery(order=SessionOrder.LAST_ACTIVE),
            SessionWindow(limit=10),
            compact_rows=True,
        )
        by_id = {str(e.session.session_id): e.preview for e in entries}
        assert by_id["listed-1"] == "在吗在吗"
    finally:
        store.close()


def test_live_session_item_strips_workspace_blocks_across_history_queued_and_inflight():
    base_session = {
        "session_key": "live-1",
        "created_at": 1000.0,
        "last_active": 1010.0,
        "running": False,
        "history": [
            {"role": "user", "content": f"{WORKSPACE_HEADER}\n\nEarlier real ask"},
            {"role": "user", "content": f"{WORKSPACE_HEADER}\n   "},
        ],
    }
    # History skips workspace-only newest message and surfaces earlier real ask.
    item = srv._session_live_item("live-1", base_session)
    assert item["preview"] == "Earlier real ask"

    # Queued user prompt strips workspace block.
    queued_session = {
        **base_session,
        "queued_prompt": {"text": f"{WORKSPACE_HEADER}\n\nQueued follow-up"},
    }
    assert srv._session_live_item("live-1", queued_session)["preview"] == "Queued follow-up"

    # Workspace-only queued prompt keeps prior real preview instead of blanking or leaking header.
    queued_ws_only = {
        **base_session,
        "queued_prompt": {"text": f"{WORKSPACE_HEADER}\n"},
    }
    assert srv._session_live_item("live-1", queued_ws_only)["preview"] == "Earlier real ask"

    # Inflight user prompt strips workspace block.
    inflight_session = {
        **base_session,
        "running": True,
        "inflight_turn": {"user": f"{WORKSPACE_HEADER}\n\nInflight ask", "assistant": ""},
    }
    assert srv._session_live_item("live-1", inflight_session)["preview"] == "Inflight ask"


def test_unclosed_workspace_tag_prose_is_preserved(profile_home):
    db = open_persistence(profile_scope(home=profile_home / "profiles" / "archivist"))
    try:
        _add_session(
            db,
            "prose-1",
            title="Bot Chat",
            ts=1000,
            hidden=True,
            messages=[
                {"role": "user", "content": "Mentioning [Hermes UI Workspace] without closing tag", "timestamp": 1000},
            ],
        )
    finally:
        db.close()

    row = _profile_row(_profiles_list(), "archivist")
    assert row["canonical_session"]["preview"] == "Mentioning [Hermes UI Workspace] without closing tag"


_IMAGE = (
    "[Hermes UI Image]\nname=rc1-icon.png\ndescription:\n"
    "[User attached image: rc1-icon.png]\n" + "多行描述\n" * 200 + "[/Hermes UI Image]"
)
_SECOND_IMAGE = "[Hermes UI Image]\nname=second.png\ndescription:\nsecond image\n[/Hermes UI Image]"
_LOOK_CLOSER = "\n[If you need a closer look, use vision_analyze with image_url: /tmp/rc1-icon.png]"
_IMAGE_PART = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}


@pytest.mark.parametrize(("message", "expected"), [
    ("纯文字消息", "纯文字消息"),
    (f"{_IMAGE}\n\nRC1 实际图片渲染", "RC1 实际图片渲染"),
    (f"{_IMAGE}\n\n{_SECOND_IMAGE}\n\n对比两张图", "对比两张图"),
    (f"{_IMAGE}\n\n{_SECOND_IMAGE}", "rc1-icon.png"),
    (f"{WORKSPACE_HEADER}\n{_IMAGE}{_LOOK_CLOSER}\n\n带工作区", "带工作区"),
    (_IMAGE[:75], "rc1-icon.png"),
    (f"{_IMAGE}{_LOOK_CLOSER}", "rc1-icon.png"),
    ([_IMAGE_PART, {"type": "text", "text": "中文分段正文"}], "中文分段正文"),
    ([{"type": "text", "text": _IMAGE}, _IMAGE_PART, {"type": "input_text", "text": "比较图片"}], "比较图片"),
    ([{"type": "text", "text": _IMAGE}, _IMAGE_PART], "rc1-icon.png"),
    ([_IMAGE_PART], "图片"),
    ([{"type": "text", "text": _IMAGE[:75]}, _IMAGE_PART, {"type": "text", "text": "后续正文"}], "后续正文"),
    ("图文\r\n\r\n[Image attached at: C:\\Temp\\图 [1].png]", "图文"),
    ("截图\n\n[Image attached at: /tmp/[Image] sample.png]", "截图"),
    ("截断\n\n[Image attached at: /tmp/draft [1].pn", "截断"),
    ("对照\n\n[Image attached at: /tmp/one.png]\n[Image attached at: /tmp/two", "对照"),
    ("正文 [Image attached at: C:\\Temp\\image", "正文"),
    ("正文\n\n[Image attached at:", "正文"),
    ("正文\n\n[Image attached a", "正文"),
    ("字" * 53 + "\n\n[Image attached at: /tmp/p.png]", "字" * 53),
    ("字" * 56 + "\n\n[Image attached at: /tmp/p.png]", "字" * 56),
    ("字" * 57 + "\n\n[Image attached at: /tmp/p.png]", "字" * 57),
    ("[Image attached at: /tmp/p.png]", "图片"),
    ("解释 [Image attached at: /tmp/p.png] 的含义", "解释 [Image attached at: /tmp/p.png] 的含义"),
    ([{"type": "text", "text": "正文\n\n[Image attached at: /tmp/p.png]"}, _IMAGE_PART,
      {"type": "text", "text": "下段"}], "正文 下段"),
], ids=["text", "long-description", "multi-image", "image-only", "workspace", "truncated", "cli-hint",
        "image-first", "separate-text", "attachment-name", "part-only", "truncated-part",
        "windows", "bracket-name", "bracket-cut", "posix-multiple", "inline-cut", "cut-colon", "cut-marker",
        "sql-cut", "sql-cut-56", "sql-cut-57", "path-only", "prose", "native-parts"])
def test_image_preview_in_session_list_and_live_history(profile_home, message, expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli.web_routers.sessions import list_router

    with open_persistence(profile_scope(home=profile_home)) as store:
        _add_session(store, "image-chat", messages=[{"role": "user", "content": message}])
    app = FastAPI()
    app.include_router(list_router)
    with TestClient(app) as client:
        response = client.get("/api/sessions")
        assert response.status_code == 200
        assert response.json()["sessions"][0]["preview"] == expected
        assert "base64" not in response.text and "[Hermes UI Image]" not in response.text
    with open_persistence(profile_scope(home=profile_home)) as store:
        assert store.messages.read_transcript("image-chat")[0].content == message
    live = {"session_key": "image-chat", "history": [{"role": "user", "content": message}]}
    assert srv._session_live_item("image-chat", live)["preview"] == expected


@pytest.mark.parametrize(("detail", "remote"), [(None, False), ("low", True), ("high", False), ("auto", True)])
def test_durable_image_preview_in_live_history_and_rosters(profile_home, tmp_path, detail, remote):
    image = tmp_path / "sample shot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    caption = "帮我看看报错"
    urls = ["https://example.org/remote.png"] if remote else []
    parts, skipped = build_native_content_parts(caption, [str(image)], image_urls=urls)
    assert not skipped
    if detail:
        parts[1]["image_url"]["detail"] = detail
    stored = _durable_content(parts)
    assert str(image) in stored and stored.count("[screenshot") == len(parts) - 1
    history = [{"role": "user", "content": stored}]
    with open_persistence(profile_scope(home=profile_home)) as store:
        _add_session(store, "native", messages=history)
        raw_holder(store)._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET chat_id = 'local-test', user_id = 'uid:owner' WHERE id = 'native'"))
        previews = [
            format_message_preview(stored),
            _latest_message_preview(store, "native"),
            srv._session_live_item("native", {"session_key": "native", "history": history})["preview"],
            _read_bot_sessions(store, "uid:owner", False)["last_session"]["preview"],
        ]
        assert previews == [caption] * 4
        assert store.messages.read_transcript("native")[0].content == stored


def test_image_preview_preserves_typed_markers_without_a_native_suffix():
    for text in ("示例\n[screenshot]", "示例\n[screenshot detail=high]",
                 "示例\n[Image attached: https://example.org/a]\n[screenshot]",
                 "说明 [Image attached at: /tmp/a] 的用法\n[screenshot]",
                 "说明\n[Image attached at: /tmp/a]\n[screenshot] 后续正文"):
        assert format_message_preview(text) == text.replace("\n", " ")
