"""Behavior contracts for /api/artifacts REST endpoints, Range streaming, security, and WS events."""

from __future__ import annotations

import base64
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import web_server
from hermes_cli.web_routers import artifacts as artifacts_router

pytest.importorskip("starlette.testclient")
from starlette.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    previous = getattr(web_server.app.state, "auth_required", None)
    web_server.app.state.auth_required = False
    test_client = TestClient(web_server.app)
    test_client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    try:
        yield test_client, tmp_path
    finally:
        test_client.close()
        if previous is None:
            if hasattr(web_server.app.state, "auth_required"):
                delattr(web_server.app.state, "auth_required")
        else:
            web_server.app.state.auth_required = previous


def test_crud_versioning_optimistic_lock_and_ws_events(client, monkeypatch):
    test_client, _home = client
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        artifacts_router,
        "_emit_artifact_event",
        lambda event_name, payload: emitted.append((event_name, payload)),
    )

    # Create (201)
    resp = test_client.post(
        "/api/artifacts",
        json={
            "title": "Sales Deck",
            "kind": "slides",
            "project": "gtm",
            "icon": "slides",
            "content": "# Slide 1\n\nHello\n\n---\n\n# Slide 2\n\nNumbers\n",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    slug = body["slug"]
    assert body["current_version"] == 1
    assert body["entry_file"] == "slides.md"
    assert emitted[-1][0] == "artifact.created"
    assert emitted[-1][1]["slug"] == slug

    # List + detail + versions + content
    listed = test_client.get("/api/artifacts", params={"kind": "slides,page", "project": "gtm"}).json()
    assert listed["total"] == 1
    assert listed["counts_by_kind"]["slides"] == 1
    assert "gtm" in listed["projects"]

    detail = test_client.get(f"/api/artifacts/{slug}").json()
    assert detail["title"] == "Sales Deck"
    assert len(detail["versions"]) == 1

    versions = test_client.get(f"/api/artifacts/{slug}/versions").json()
    assert versions["current_version"] == 1
    assert len(versions["versions"]) == 1

    content = test_client.get(f"/api/artifacts/{slug}/versions/1/content").json()
    assert content["encoding"] == "utf-8"
    assert "# Slide 1" in content["content"]

    # Optimistic lock conflict on POST -> 409 with exact top-level shape
    conflict = test_client.post(
        "/api/artifacts",
        json={"slug": slug, "base_version": 99, "title": "Sales Deck", "kind": "slides", "content": "x"},
    )
    assert conflict.status_code == 409
    assert conflict.json() == {"error": "version_conflict", "current_version": 1}

    # Deko-style PATCH /edit -> 422 on non-unique or missing match
    bad_edit = test_client.patch(
        f"/api/artifacts/{slug}/edit",
        json={"base_version": 1, "edits": [{"old_text": "DoesNotExist", "new_text": "X"}]},
    )
    assert bad_edit.status_code == 422

    # Deko-style PATCH /edit -> 409 on stale base_version
    stale_edit = test_client.patch(
        f"/api/artifacts/{slug}/edit",
        json={"base_version": 0, "edits": [{"old_text": "Numbers", "new_text": "Metrics"}]},
    )
    assert stale_edit.status_code == 409
    assert stale_edit.json() == {"error": "version_conflict", "current_version": 1}

    # Valid edit -> v2 (200)
    ok_edit = test_client.patch(
        f"/api/artifacts/{slug}/edit",
        json={
            "base_version": 1,
            "edits": [{"old_text": "Numbers", "new_text": "Metrics\n\nNote: Q4 highlight"}],
            "label": "add note",
        },
    )
    assert ok_edit.status_code == 200, ok_edit.text
    assert ok_edit.json()["current_version"] == 2
    assert emitted[-1][0] == "artifact.updated"

    # Metadata PATCH does NOT bump version
    meta_patch = test_client.patch(
        f"/api/artifacts/{slug}",
        json={"title": "Q4 Sales Deck", "summary": "Executive slide deck"},
    )
    assert meta_patch.status_code == 200
    assert meta_patch.json()["current_version"] == 2
    assert meta_patch.json()["title"] == "Q4 Sales Deck"
    assert meta_patch.json()["summary"] == "Executive slide deck"

    # Delete -> 200 + artifact.deleted event, then 404
    deleted = test_client.delete(f"/api/artifacts/{slug}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "slug": slug}
    assert emitted[-1][0] == "artifact.deleted"
    assert test_client.get(f"/api/artifacts/{slug}").status_code == 404


def test_auto_source_idempotency(client):
    test_client, _home = client
    payload = {
        "title": "Captured Code",
        "kind": "code",
        "source": "auto",
        "session_id": "sess-auto-1",
        "language": "python",
        "content": "print('hello')\n",
        "content_hash": "deadbeef1234",
    }
    first = test_client.post("/api/artifacts", json=payload)
    assert first.status_code == 201, first.text
    second = test_client.post("/api/artifacts", json=payload)
    assert second.status_code == 200, second.text
    assert second.json()["slug"] == first.json()["slug"]
    assert second.json()["current_version"] == 1


def test_file_streaming_range_headers_and_traversal_blocked(client):
    test_client, home = client
    pdf_bytes = b"%PDF-1.4\n" + bytes(range(256)) * 4
    created = test_client.post(
        "/api/artifacts",
        json={
            "title": "Sample PDF",
            "kind": "pdf",
            "entry_file": "sample.pdf",
            "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
        },
    ).json()
    slug = created["slug"]

    # Full file stream with required security headers
    full = test_client.get(f"/api/artifacts/{slug}/versions/1/files/sample.pdf")
    assert full.status_code == 200
    assert full.content == pdf_bytes
    assert full.headers["content-type"].startswith("application/pdf")
    assert full.headers["cache-control"] == "no-store"
    assert full.headers["x-content-type-options"] == "nosniff"
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers.get("etag")

    # Partial Range request (206)
    partial = test_client.get(
        f"/api/artifacts/{slug}/versions/1/files/sample.pdf",
        headers={"Range": "bytes=0-15"},
    )
    assert partial.status_code == 206
    assert partial.content == pdf_bytes[:16]
    assert partial.headers["content-range"] == f"bytes 0-15/{len(pdf_bytes)}"

    # Out-of-bounds range -> 416
    bad_range = test_client.get(
        f"/api/artifacts/{slug}/versions/1/files/sample.pdf",
        headers={"Range": f"bytes={len(pdf_bytes) + 10}-{len(pdf_bytes) + 20}"},
    )
    assert bad_range.status_code == 416

    # Path traversal via encoded dotdot, backslash, and symlink escape -> strict 403
    for bad in ("%2e%2e/manifest.json", "..%2fmanifest.json", "sub\\..\\..\\manifest.json"):
        res = test_client.get(f"/api/artifacts/{slug}/versions/1/files/{bad}")
        assert res.status_code == 403, f"expected 403 for {bad}, got {res.status_code}"

    # Planted symlink escaping version dir -> strict 403
    secret = home / ".env"
    secret.write_text("SECRET_KEY=topsecret\n", encoding="utf-8")
    v1_dir = home / "artifacts" / slug / "versions" / "v1"
    (v1_dir / "leak.txt").symlink_to(secret)
    leak = test_client.get(f"/api/artifacts/{slug}/versions/1/files/leak.txt")
    assert leak.status_code == 403


def test_reindex_endpoint_and_status_capability(client):
    test_client, home = client
    out_dir = home / "work"
    out_dir.mkdir()
    doc = out_dir / "notes.md"
    doc.write_text("# Meeting Notes\n", encoding="utf-8")

    conn = sqlite3.connect(str(home / "state.db"))
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT 'cli',
                started_at REAL NOT NULL DEFAULT 1700000000.0, cwd TEXT, title TEXT, profile_name TEXT);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT, tool_calls TEXT, tool_name TEXT,
                timestamp REAL NOT NULL DEFAULT 1700000001.0);
            """
        )
        conn.execute("INSERT INTO sessions (id, cwd, title) VALUES ('s1', ?, 'Standup')", (str(out_dir),))
        conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('s1', 'assistant', ?)", (f"已保存到 `{doc}`",))
        conn.commit()
    finally:
        conn.close()

    reindex = test_client.post("/api/artifacts/reindex", json={"full": True})
    assert reindex.status_code == 200, reindex.text
    stats = reindex.json()
    assert stats["scanned_sessions"] == 1
    assert stats["indexed_artifacts"] >= 1
    assert isinstance(stats["duration_ms"], int)

    status = test_client.get("/api/status").json()
    assert status.get("capabilities", {}).get("artifacts") is True


def test_auto_external_file_streaming_and_boundary_and_event_contract(client):
    from tui_gateway.contracts import registry as contract_registry

    test_client, home = client
    work = home / "workspace"
    work.mkdir()
    doc = work / "report.md"
    doc.write_text("# Auto Streamed Report\n", encoding="utf-8")

    conn = sqlite3.connect(str(home / "state.db"))
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT 'cli',
                started_at REAL NOT NULL DEFAULT 1700000000.0, cwd TEXT, title TEXT, profile_name TEXT);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT, tool_calls TEXT, tool_name TEXT,
                timestamp REAL NOT NULL DEFAULT 1700000001.0);
            """
        )
        conn.execute("INSERT INTO sessions (id, cwd, title) VALUES ('s-ext', ?, 'Ext')", (str(work),))
        conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('s-ext', 'assistant', ?)", (f"写入 `{doc}`",))
        conn.commit()
    finally:
        conn.close()

    test_client.post("/api/artifacts/reindex", json={"full": True})
    items = test_client.get("/api/artifacts", params={"source": "auto"}).json()["items"]
    auto_slug = items[0]["slug"]

    # Valid entry file streams with expected content
    ok_file = test_client.get(f"/api/artifacts/{auto_slug}/versions/1/files/report.md")
    assert ok_file.status_code == 200
    assert ok_file.text == "# Auto Streamed Report\n"

    # Requesting a different file name on an external auto artifact is rejected (403)
    wrong_file = test_client.get(f"/api/artifacts/{auto_slug}/versions/1/files/other.md")
    assert wrong_file.status_code == 403

    # Emitted payload conforms strictly to tui_gateway contract registry
    payload = artifacts_router._artifact_event_payload(items[0])
    for event_name in artifacts_router.ARTIFACT_EVENTS:
        contract_registry.check_payload(event_name, payload)

    # Missing session token is rejected (401)
    unauth = TestClient(web_server.app)
    try:
        assert unauth.get("/api/artifacts").status_code == 401
    finally:
        unauth.close()


def test_post_existing_slug_without_base_version_conflicts_and_edit_clears_project(client):
    test_client, _home = client
    created = test_client.post(
        "/api/artifacts",
        json={
            "slug": "custom-slug",
            "title": "Page",
            "kind": "page",
            "project": "alpha",
            "files": [
                {"as": "index.html", "content": "<h1>Hi</h1>"},
                {"as": "notes.txt", "content": "line 1\nline 2\n"},
            ],
        },
    )
    assert created.status_code == 201

    # Re-posting same slug without base_version returns 409 conflict
    conflict = test_client.post(
        "/api/artifacts",
        json={"slug": "custom-slug", "title": "Overwrite?", "kind": "page", "content": "<h1>No</h1>"},
    )
    assert conflict.status_code == 409
    assert conflict.json() == {"error": "version_conflict", "current_version": 1}

    # Edit non-entry file and explicitly clear project to null
    edited = test_client.patch(
        "/api/artifacts/custom-slug/edit",
        json={
            "base_version": 1,
            "path": "notes.txt",
            "edits": [
                {"old_text": "line 1", "new_text": "LINE ONE"},
                {"old_text": "line 2", "new_text": "LINE TWO"},
            ],
            "project": None,
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["project"] is None
    assert edited.json()["current_version"] == 2
    txt = test_client.get("/api/artifacts/custom-slug/versions/2/content", params={"path": "notes.txt"}).json()
    assert txt["content"] == "LINE ONE\nLINE TWO\n"


def test_published_markdown_api_exposes_file_path_and_auto_summary(client):
    test_client, home = client
    resp = test_client.post(
        "/api/artifacts",
        json={
            "title": "Weekly Digest",
            "kind": "markdown",
            "content": "---\ntopic: weekly\n---\n\n# Weekly Digest\n\nDelivery velocity rose 24%. Export pipeline is now ready.\n",
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    slug = created["slug"]
    expected_path = str((home / "artifacts" / slug / "versions" / "v1" / "doc.md").resolve())
    assert created["file_path"] == expected_path
    assert created["summary"] == "Delivery velocity rose 24%. Export pipeline is now ready."

    detail = test_client.get(f"/api/artifacts/{slug}").json()
    assert detail["file_path"] == expected_path
    assert detail["summary"] == created["summary"]

    listed = test_client.get("/api/artifacts", params={"kind": "markdown"}).json()
    assert listed["items"][0]["file_path"] == expected_path
    assert listed["items"][0]["summary"] == created["summary"]
