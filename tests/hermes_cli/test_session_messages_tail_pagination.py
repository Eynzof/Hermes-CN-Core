"""Regression tests for P-205 tail-window pagination, turn alignment, ETag/304, and lock-free reads.

Covers ``GET /api/sessions/{session_id}/messages`` with ``tail=1``, ``before_id``,
``min_turns``/``max_bytes``, ``oldest_id``/``total_count``/``revision`` pagination metadata,
pre-row-read ``If-None-Match`` (``304 Not Modified``), lock-free read isolation, and
multi-profile ``native_http`` compatibility.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


def _build_app() -> FastAPI:
    from hermes_cli.web_routers.sessions import manage_router

    app = FastAPI()
    app.include_router(manage_router)
    return app


def _seed_turns(home: Path, session_id: str, turn_count: int, *, tools_per_turn: int = 0) -> None:
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, session_id, "desktop")
        rows: list[NewMessage] = []
        for turn in range(turn_count):
            rows.append(NewMessage.from_live({"role": "user", "content": f"user prompt {turn}"}))
            if tools_per_turn > 0:
                tool_calls = [
                    {
                        "id": f"call-{turn}-{idx}",
                        "type": "function",
                        "function": {"name": "terminal", "arguments": f'{{"command":"echo {turn}-{idx}"}}'},
                    }
                    for idx in range(tools_per_turn)
                ]
                rows.append(NewMessage.from_live({
                    "role": "assistant",
                    "content": f"running tools for turn {turn}",
                    "tool_calls": tool_calls,
                }))
                for idx in range(tools_per_turn):
                    rows.append(NewMessage.from_live({
                        "role": "tool",
                        "tool_call_id": f"call-{turn}-{idx}",
                        "tool_name": "terminal",
                        "content": f"tool output {turn}-{idx}: " + ("x" * 60),
                    }))
            rows.append(NewMessage.from_live({"role": "assistant", "content": f"assistant reply {turn}"}))
        if rows:
            store.messages.append_batch(session_id, rows)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    with TestClient(_build_app()) as client:
        yield home, client


def test_empty_and_short_session_tail_pagination(env):
    home, client = env
    _seed_turns(home, "empty-chat", 0)
    _seed_turns(home, "short-chat", 3)

    empty_resp = client.get("/api/sessions/empty-chat/messages?tail=1&limit=40")
    assert empty_resp.status_code == 200
    assert empty_resp.headers.get("etag")
    empty_body = empty_resp.json()
    assert empty_body["messages"] == []
    assert empty_body["pagination"]["has_more"] is False
    assert empty_body["pagination"]["oldest_id"] is None
    assert empty_body["pagination"]["total_count"] == 0
    assert empty_body["pagination"]["revision"]

    short_resp = client.get("/api/sessions/short-chat/messages?tail=1&limit=40")
    assert short_resp.status_code == 200
    short_body = short_resp.json()
    assert len(short_body["messages"]) == 6
    assert [m["content"] for m in short_body["messages"]] == [
        "user prompt 0", "assistant reply 0",
        "user prompt 1", "assistant reply 1",
        "user prompt 2", "assistant reply 2",
    ]
    assert short_body["pagination"]["has_more"] is False
    assert short_body["pagination"]["oldest_id"] == short_body["messages"][0]["id"]
    assert short_body["pagination"]["total_count"] == 6


def test_backward_compatible_no_param_call_returns_full_session(env):
    home, client = env
    _seed_turns(home, "compat-chat", 25)  # 50 messages

    resp = client.get("/api/sessions/compat-chat/messages")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["messages"]) == 50
    assert body["pagination"]["has_more"] is False
    assert body["pagination"]["total_count"] == 50
    assert body["pagination"]["oldest_id"] == body["messages"][0]["id"]
    assert body["messages"][0]["content"] == "user prompt 0"
    assert body["messages"][-1]["content"] == "assistant reply 24"


@pytest.mark.parametrize("include_compacted", [False, True])
def test_long_session_before_id_pagination_has_no_duplicates_or_gaps(env, include_compacted):
    home, client = env
    _seed_turns(home, "long-chat", 60)  # 120 messages

    full = client.get(
        f"/api/sessions/long-chat/messages?include_compacted={str(include_compacted).lower()}"
    ).json()["messages"]
    assert len(full) == 120
    expected_ids = [m["id"] for m in full]

    pages: list[list[dict]] = []
    before_id = None
    for _ in range(10):
        params = {"tail": "1", "limit": "40", "include_compacted": str(include_compacted).lower()}
        if before_id is not None:
            params["before_id"] = str(before_id)
        resp = client.get("/api/sessions/long-chat/messages", params=params)
        assert resp.status_code == 200
        body = resp.json()
        page_msgs = body["messages"]
        assert len(page_msgs) == 40
        assert [m["id"] for m in page_msgs] == sorted(m["id"] for m in page_msgs)
        assert body["pagination"]["total_count"] == 120
        assert body["pagination"]["oldest_id"] == page_msgs[0]["id"]
        pages.append(page_msgs)
        if not body["pagination"]["has_more"]:
            break
        before_id = body["pagination"]["oldest_id"]

    assert len(pages) == 3
    reconstructed = [m["id"] for page in reversed(pages) for m in page]
    assert reconstructed == expected_ids
    assert len(set(reconstructed)) == 120

    # Paging strictly before the very first message returns empty with has_more=False.
    oldest = expected_ids[0]
    if oldest > 1:
        past = client.get(
            "/api/sessions/long-chat/messages",
            params={"tail": "1", "limit": "40", "before_id": str(oldest),
                    "include_compacted": str(include_compacted).lower()},
        ).json()
        assert past["messages"] == []
        assert past["pagination"]["has_more"] is False


def test_turn_aligned_tail_avoids_orphan_tools_and_walks_full_history(env):
    home, client = env
    # 12 turns * (1 user + 1 assistant + 4 tool + 1 final assistant) = 84 rows
    _seed_turns(home, "tool-heavy", 12, tools_per_turn=4)
    full_ids = [m["id"] for m in client.get("/api/sessions/tool-heavy/messages").json()["messages"]]
    assert len(full_ids) == 84

    collected_pages: list[list[dict]] = []
    cursor = None
    for _ in range(10):
        params = {"order": "latest", "limit": "60", "min_turns": "3"}
        if cursor is not None:
            params["before_cursor"] = cursor
        resp = client.get("/api/sessions/tool-heavy/messages", params=params)
        assert resp.status_code == 200
        body = resp.json()
        msgs = body["messages"]
        assert msgs
        assert msgs[0]["role"] == "user"
        assert body["pagination"]["turn_aligned"] is True
        collected_pages.append(msgs)
        if not body["pagination"]["has_more"]:
            break
        cursor = body["pagination"]["next_cursor"]
        assert cursor

    reconstructed = [m["id"] for page in reversed(collected_pages) for m in page]
    assert reconstructed == full_ids

    # max_bytes stops at a clean turn boundary while guaranteeing >= 1 complete turn.
    capped = client.get(
        "/api/sessions/tool-heavy/messages",
        params={"order": "latest", "limit": "60", "min_turns": "6", "max_bytes": "1024"},
    ).json()
    assert capped["messages"][0]["role"] == "user"
    assert capped["pagination"]["has_more"] is True
    assert len(capped["messages"]) < 42


def test_etag_if_none_match_304_skips_row_reads_and_invalidates_on_append(env, monkeypatch):
    home, client = env
    _seed_turns(home, "etag-chat", 10)

    first = client.get("/api/sessions/etag-chat/messages?tail=1&limit=10")
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert first.headers["cache-control"] == "no-cache"
    rev1 = first.json()["pagination"]["revision"]

    from persistence.sqlite.conversation.messages import SQLiteMessageRepository

    def _forbid_row_read(*args, **kwargs):
        raise AssertionError("304 Not Modified must short-circuit before read_transcript_page")

    with monkeypatch.context() as mp:
        mp.setattr(SQLiteMessageRepository, "read_transcript_page", _forbid_row_read)
        hit = client.get(
            "/api/sessions/etag-chat/messages?tail=1&limit=10",
            headers={"If-None-Match": etag},
        )
        assert hit.status_code == 304
        assert hit.content == b""
        assert hit.headers["etag"] == etag

        weak_hit = client.get(
            "/api/sessions/etag-chat/messages?tail=1&limit=10",
            headers={"If-None-Match": f"W/{etag}"},
        )
        assert weak_hit.status_code == 304

    with open_persistence(profile_scope(home=home)) as store:
        store.messages.append_batch("etag-chat", [
            NewMessage.from_live({"role": "user", "content": "new follow-up"}),
            NewMessage.from_live({"role": "assistant", "content": "fresh reply"}),
        ])

    after = client.get(
        "/api/sessions/etag-chat/messages?tail=1&limit=10",
        headers={"If-None-Match": etag},
    )
    assert after.status_code == 200
    assert after.headers["etag"] != etag
    assert after.json()["pagination"]["revision"] != rev1
    assert after.json()["messages"][-1]["content"] == "fresh reply"


def test_invalid_tail_parameter_combinations_return_400(env):
    home, client = env
    _seed_turns(home, "val-chat", 5)

    for qs in (
        "tail=1&order=oldest",
        "before_id=5&order=oldest",
        "before_id=5&offset=1",
        "before_id=5&before_cursor=abc",
        "min_turns=3&order=oldest",
        "min_turns=3&offset=1",
    ):
        resp = client.get(f"/api/sessions/val-chat/messages?{qs}")
        assert resp.status_code == 400, f"expected 400 for {qs}, got {resp.status_code}"


def test_read_only_tail_query_never_acquires_write_lock_and_tolerates_concurrent_writer(env, monkeypatch):
    home, client = env
    _seed_turns(home, "lockfree-chat", 15)

    import hermes_cli.web_server_sessions as wss

    def _forbid_maintenance(*args, **kwargs):
        raise AssertionError("read-only message history query must not touch session maintenance write lock")

    monkeypatch.setattr(wss, "_with_session_maintenance", _forbid_maintenance)

    # Simulate another session holding an open WAL write transaction on state.db.
    writer = sqlite3.connect(str(home / "state.db"), isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO sessions(id, source, started_at) VALUES (?, ?, ?)",
            ("other-streaming-session", "desktop", 1700000000.0),
        )
        resp = client.get("/api/sessions/lockfree-chat/messages?tail=1&limit=10")
        assert resp.status_code == 200
        assert len(resp.json()["messages"]) == 10
        assert resp.json()["pagination"]["has_more"] is True
    finally:
        writer.execute("ROLLBACK")
        writer.close()


@pytest.mark.asyncio
async def test_multi_profile_isolation_and_native_http_scope_compatibility(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_home = tmp_path / ".hermes"
    work_home = default_home / "profiles" / "work"
    default_home.mkdir(parents=True)
    work_home.mkdir(parents=True)
    (work_home / "config.yaml").write_text("model: {}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(default_home))

    _seed_turns(default_home, "shared-sid", 8)
    _seed_turns(work_home, "shared-sid", 15)

    with TestClient(_build_app()) as client:
        default_page = client.get("/api/sessions/shared-sid/messages?tail=1&limit=10").json()
        work_page = client.get("/api/sessions/shared-sid/messages?profile=work&tail=1&limit=10").json()

        assert default_page["profile"] == "default"
        assert default_page["pagination"]["total_count"] == 16
        assert work_page["profile"] == "work"
        assert work_page["pagination"]["total_count"] == 30
        assert work_page["pagination"]["has_more"] is True

        older_work = client.get(
            "/api/sessions/shared-sid/messages",
            params={"profile": "work", "tail": "1", "limit": "10",
                    "before_id": str(work_page["pagination"]["oldest_id"])},
        ).json()
        assert older_work["profile"] == "work"
        assert len(older_work["messages"]) == 10
        assert older_work["messages"][-1]["id"] < work_page["messages"][0]["id"]

    # Verify native_http._check_profile_scope accepts same-profile tail queries and rejects foreign profiles.
    from starlette.datastructures import Headers, QueryParams
    from hermes_cli.dashboard_auth.native_http import _check_profile_scope

    def _fake_request(profile_query: str):
        req = MagicMock()
        req.method = "GET"
        req.url.path = "/api/sessions/shared-sid/messages"
        req.query_params = QueryParams(
            [("profile", profile_query), ("tail", "1"), ("limit", "40"), ("before_id", "20")]
        )
        req.headers = Headers({"if-none-match": '"abc123"'})
        req.json = AsyncMock(side_effect=ValueError("no body"))
        return req

    await _check_profile_scope(_fake_request("work"), str(work_home.resolve()))
    with pytest.raises(PermissionError, match="profile_scope_mismatch"):
        await _check_profile_scope(_fake_request("default"), str(work_home.resolve()))
