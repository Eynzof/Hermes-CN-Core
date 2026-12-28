"""[CN-fork] P-202: M1 multi-profile REST & native-HTTP parity (upload, file-upload filename, kanban reassign)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.dashboard_auth.native_http import _check_profile_scope
from hermes_cli.web_routers import cn_fork, uploads


def _prepare_profiles(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    root = tmp_path / "hermes-home"
    work = root / "profiles" / "work"
    root.mkdir(parents=True)
    work.mkdir(parents=True)
    (root / "config.yaml").write_text("model:\n  default: test\n", encoding="utf-8")
    (work / "config.yaml").write_text("model:\n  default: test-work\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root, work


def test_cn_upload_honors_explicit_profile_query_and_rejects_missing_profile(
    tmp_path: Path, monkeypatch
) -> None:
    root, work = _prepare_profiles(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(cn_fork.router)
    client = TestClient(app)

    res = client.post(
        "/api/upload?profile=work",
        data={"session_id": "sess-1"},
        files={"file": ("notes.txt", b"hello-work", "text/plain")},
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    saved = Path(payload["path"])
    assert saved.is_file()
    assert saved.resolve().is_relative_to((work / "uploads" / "sess-1").resolve())
    assert not (root / "uploads" / "sess-1").exists()

    missing = client.post(
        "/api/upload?profile=does-not-exist",
        data={"session_id": "sess-1"},
        files={"file": ("notes.txt", b"nope", "text/plain")},
    )
    assert missing.status_code in (400, 404)

    conflict = client.post(
        "/api/upload?profile=default",
        data={"session_id": "sess-1", "profile": "work"},
        files={"file": ("notes.txt", b"nope", "text/plain")},
    )
    assert conflict.status_code == 400, conflict.text


def test_cn_upload_enforces_native_http_scope_on_multipart_profile_field(
    tmp_path: Path, monkeypatch
) -> None:
    root, work = _prepare_profiles(tmp_path, monkeypatch)
    app = FastAPI()

    @app.middleware("http")
    async def _attach_principal(request, call_next):
        request.state.native_http_principal = {
            "profile_id": str(root.resolve()),
            "purpose": "native-http",
            "capabilities": frozenset({"http:owner"}),
        }
        return await call_next(request)

    app.include_router(cn_fork.router)
    client = TestClient(app)

    # Cross-profile multipart field must be rejected with 403 even without query param.
    denied = client.post(
        "/api/upload",
        data={"session_id": "sess-1", "profile": "work"},
        files={"file": ("notes.txt", b"escape-attempt", "text/plain")},
    )
    assert denied.status_code == 403, denied.text
    assert denied.json().get("detail") == "profile_scope_mismatch"
    assert not (work / "uploads" / "sess-1").exists()

    # Cross-profile multipart field alongside in-scope query param must also be 403.
    denied_mixed = client.post(
        "/api/upload?profile=default",
        data={"session_id": "sess-1", "profile": "work"},
        files={"file": ("notes.txt", b"escape-attempt-2", "text/plain")},
    )
    assert denied_mixed.status_code == 403, denied_mixed.text
    assert not (work / "uploads" / "sess-1").exists()

    # In-scope multipart field succeeds and lands inside the ticket's home.
    allowed = client.post(
        "/api/upload",
        data={"session_id": "sess-1", "profile": "default"},
        files={"file": ("ok.txt", b"ok-default", "text/plain")},
    )
    assert allowed.status_code == 200, allowed.text
    saved = Path(allowed.json()["path"])
    assert saved.resolve().is_relative_to((root / "uploads" / "sess-1").resolve())


def test_chat_file_upload_includes_filename_for_desktop_schema(
    tmp_path: Path, monkeypatch
) -> None:
    root, _work = _prepare_profiles(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(uploads.router)
    client = TestClient(app)

    res = client.post(
        "/api/chat/file-upload",
        files={"file": ("diagram.png", b"\x89PNG\r\n\x1a\n1234", "image/png")},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    saved = Path(body["path"])
    assert saved.resolve().is_relative_to((root / "uploads").resolve())
    assert body.get("filename") == saved.name


def test_kanban_reassign_assignee_profile_avoids_native_http_scope_collision(
    tmp_path: Path, monkeypatch
) -> None:
    root, _work = _prepare_profiles(tmp_path, monkeypatch)
    from plugins.kanban.dashboard import plugin_api as kanban_api

    class _FakeRequest:
        method = "POST"
        url = SimpleNamespace(path="/api/plugins/kanban/tasks/t_1/reassign")
        query_params = SimpleNamespace(getlist=lambda _k: [], get=lambda _k: None)
        headers = {"content-type": "application/json"}

        def __init__(self, body: dict):
            self._body = body

        async def json(self):
            return self._body

    # Under native_http scope for the default home, `assignee_profile` must pass
    # without colliding with `body["profile"]` tenant enforcement.
    asyncio.run(
        _check_profile_scope(
            _FakeRequest({"assignee_profile": "work", "reclaim_first": True}),
            str(root.resolve()),
        )
    )

    body = kanban_api.ReassignBody(assignee_profile="work", reclaim_first=True)
    captured: list[tuple] = []

    class _Ctx:
        def __enter__(self):
            return ("default", object())

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(kanban_api, "_board_conn", lambda _board: _Ctx())
    monkeypatch.setattr(
        kanban_api.kanban_db,
        "reassign_task",
        lambda _conn, tid, profile, *, reclaim_first, reason: (
            captured.append((tid, profile, reclaim_first, reason)) or True
        ),
    )

    out = kanban_api.reassign_task_endpoint("t_1", body, board="default")
    assert out == {"ok": True, "task_id": "t_1", "assignee": "work"}
    assert captured == [("t_1", "work", True, None)]

    # Legacy `profile` field continues to work identically.
    legacy_body = kanban_api.ReassignBody(profile="work", reclaim_first=False)
    out_legacy = kanban_api.reassign_task_endpoint("t_2", legacy_body, board="default")
    assert out_legacy == {"ok": True, "task_id": "t_2", "assignee": "work"}
