"""Behavior contracts for /api/fs/export-report routes (preflight, snapshot export, guards)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from hermes_cli import web_server
from hermes_cli.web_routers import report_export

pytest.importorskip("starlette.testclient")
from starlette.testclient import TestClient

APPROVED = """# Review

Handling time fell 32%.[1] See the [plan](https://example.org/plan).

| Metric | Value |
| --- | --- |
| Handling time | -32% [1] |

## Sources

[1] https://example.com/pilot — Pilot results
"""


@pytest.fixture
def client():
    previous = getattr(web_server.app.state, "auth_required", None)
    web_server.app.state.auth_required = False
    test_client = TestClient(web_server.app)
    test_client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    try:
        yield test_client
    finally:
        test_client.close()
        if previous is None:
            if hasattr(web_server.app.state, "auth_required"):
                delattr(web_server.app.state, "auth_required")
        else:
            web_server.app.state.auth_required = previous


@pytest.fixture
def report(tmp_path):
    path = tmp_path / "review.md"
    path.write_text(APPROVED.replace("32%", "30%"), encoding="utf-8")
    return path


def test_preflight_and_markdown_export_without_documents_env(client, report, monkeypatch):
    monkeypatch.setattr(report_export, "_documents_python", lambda: None)

    preflight = client.get("/api/fs/export-report/preflight", params={"path": str(report)})
    assert preflight.status_code == 200, preflight.text
    formats = preflight.json()["formats"]
    assert formats["md"] == {"available": True}
    assert formats["docx"] == {"available": False, "reason": "documents_env_missing"}
    assert formats["pdf"] == {"available": False, "reason": "documents_env_missing"}

    resp = client.post("/api/fs/export-report", json={"path": str(report), "content": APPROVED})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    out = report.parent / "review-export"
    assert body["out_dir"] == str(out)
    assert (out / "review.md").read_text(encoding="utf-8") == APPROVED
    assert body["outputs"]["md"]["verified"] is True
    assert body["formats"]["docx"]["reason"] == "documents_env_missing"
    assert not (out / "review.docx").exists()

    record = json.loads((out / "review.export.json").read_text(encoding="utf-8"))
    assert record["outputs"]["md"]["path"] == "review.md"
    assert str(report.parent) not in json.dumps(record)

    # Retrying writes into a separate folder rather than clobbering the previous export.
    second = client.post("/api/fs/export-report", json={"path": str(report), "content": APPROVED})
    assert second.status_code == 200
    assert second.json()["out_dir"] != body["out_dir"]


def test_dangling_citation_refused_and_symlink_write_blocked(client, report, monkeypatch):
    monkeypatch.setattr(report_export, "_documents_python", lambda: None)
    dangling = APPROVED.replace("fell 32%.[1]", "fell 32%.[2]")
    resp = client.post("/api/fs/export-report", json={"path": str(report), "content": dangling})
    assert resp.status_code == 422
    assert not list(report.parent.glob("review-export*"))

    # Planted symlink at manifest path must be rejected with 403 before anything writes.
    secret = report.parent / ".env"
    secret.write_text("OPENAI_API_KEY=sk-test\n", encoding="utf-8")
    out = report.parent / "review-export"
    out.mkdir()
    (out / "review.export.json").symlink_to(secret)
    blocked = client.post("/api/fs/export-report", json={"path": str(report), "content": APPROVED})
    assert blocked.status_code == 403
    assert secret.read_text(encoding="utf-8") == "OPENAI_API_KEY=sk-test\n"


def test_missing_helper_degrades_gracefully_with_json(client, report, monkeypatch):
    monkeypatch.setattr(report_export, "_helper_script", lambda: Path(report.parent / "missing_helper.py"))
    preflight = client.get("/api/fs/export-report/preflight", params={"path": str(report)})
    assert preflight.status_code == 200
    formats = preflight.json()["formats"]
    assert all(not entry["available"] and entry.get("reason") == "helper_missing" for entry in formats.values())

    export_resp = client.post("/api/fs/export-report", json={"path": str(report), "content": APPROVED})
    assert export_resp.status_code == 503
    assert "detail" in export_resp.json()


def test_invalid_formats_and_docx_export_when_available(client, report, monkeypatch):
    bad = client.post("/api/fs/export-report", json={"path": str(report), "content": APPROVED, "formats": ["rtf"]})
    assert bad.status_code == 400

    pytest.importorskip("docx")
    monkeypatch.setattr(report_export, "_documents_python", lambda: Path(sys.executable))
    resp = client.post(
        "/api/fs/export-report",
        json={"path": str(report), "content": APPROVED, "formats": ["md", "docx"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["outputs"]["docx"]["verified"] is True
    assert set(body["outputs"]["docx"]["link_targets"]) == {"https://example.com/pilot", "https://example.org/plan"}


def test_remote_workspace_refused_cleanly_in_preflight_and_export(client, report, monkeypatch):
    monkeypatch.setattr(report_export, "_remote_fs_backend", lambda path, profile: object())

    preflight = client.get("/api/fs/export-report/preflight", params={"path": str(report)})
    assert preflight.status_code == 200
    formats = preflight.json()["formats"]
    assert all(
        entry == {"available": False, "reason": "remote_workspace"}
        for entry in formats.values()
    )

    export_resp = client.post("/api/fs/export-report", json={"path": str(report), "content": APPROVED})
    assert export_resp.status_code == 409
    assert export_resp.json()["detail"] == "remote_workspace"
