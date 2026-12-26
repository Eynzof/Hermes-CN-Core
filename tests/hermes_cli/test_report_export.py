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


def test_published_artifact_exports_to_exports_dir_keeping_versions_immutable(client, tmp_path, monkeypatch):
    from hermes_cli.artifacts import ArtifactStore

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(report_export, "_documents_python", lambda: None)

    store = ArtifactStore(hermes_home=tmp_path)
    detail, _ = store.publish(
        title="Q4 Review",
        kind="markdown",
        entry_file="quarterly.md",
        content=APPROVED,
    )
    slug = detail["slug"]
    artifact_file = detail["file_path"]
    assert artifact_file is not None
    version_dir = (tmp_path / "artifacts" / slug / "versions" / "v1").resolve()
    assert Path(artifact_file) == version_dir / "quarterly.md"
    before_entries = sorted(p.name for p in version_dir.iterdir())
    before_bytes = (version_dir / "quarterly.md").read_bytes()

    # Preflight + export succeed even when a locked managed root and SSH workspace are active.
    locked_root = tmp_path / "locked_workspace"
    locked_root.mkdir()
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(locked_root))
    monkeypatch.setattr(report_export, "_remote_fs_backend", lambda path, profile: object())

    preflight = client.get("/api/fs/export-report/preflight", params={"path": artifact_file})
    assert preflight.status_code == 200, preflight.text
    assert preflight.json()["formats"]["md"] == {"available": True}
    assert preflight.json()["formats"]["docx"] == {"available": False, "reason": "documents_env_missing"}

    first = client.post("/api/fs/export-report", json={"path": artifact_file, "content": APPROVED})
    assert first.status_code == 200, first.text
    first_body = first.json()
    expected_out = (tmp_path / "artifacts" / slug / "exports" / "quarterly-v1-export").resolve()
    assert Path(first_body["out_dir"]).resolve() == expected_out
    assert (expected_out / "quarterly.md").read_text(encoding="utf-8") == APPROVED
    assert (expected_out / "quarterly.export.json").is_file()
    assert first_body["outputs"]["md"]["verified"] is True

    # Immutable version directory remains completely untouched.
    assert sorted(p.name for p in version_dir.iterdir()) == before_entries
    assert (version_dir / "quarterly.md").read_bytes() == before_bytes

    # Retry lands in a sibling suffixed directory under artifacts/<slug>/exports/.
    second = client.post("/api/fs/export-report", json={"path": artifact_file, "content": APPROVED})
    assert second.status_code == 200, second.text
    second_out = Path(second.json()["out_dir"]).resolve()
    assert second_out != expected_out
    assert second_out.parent == expected_out.parent
    assert second_out.name.startswith("quarterly-v1-export-")
    assert sorted(p.name for p in version_dir.iterdir()) == before_entries


def test_artifact_export_guards_still_block_sensitive_files_and_symlinks(client, tmp_path, monkeypatch):
    from hermes_cli.artifacts import ArtifactStore

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(report_export, "_documents_python", lambda: None)

    # Sensitive files under HERMES_HOME must remain strictly blocked (403).
    for sensitive_name in (".env", "auth.json", "config.yaml", "state.db"):
        sensitive_file = tmp_path / sensitive_name
        sensitive_file.write_text("SECRET=1\n", encoding="utf-8")
        resp = client.post("/api/fs/export-report", json={"path": str(sensitive_file), "content": APPROVED})
        assert resp.status_code == 403, f"expected 403 for {sensitive_name}, got {resp.status_code}"

    # Symlink planted at artifacts/<slug>/exports must be rejected (403).
    store = ArtifactStore(hermes_home=tmp_path)
    detail, _ = store.publish(title="Guard Check", kind="markdown", content=APPROVED)
    slug = detail["slug"]
    escape_dir = tmp_path / "outside"
    escape_dir.mkdir()
    exports_link = tmp_path / "artifacts" / slug / "exports"
    exports_link.symlink_to(escape_dir)
    blocked = client.post("/api/fs/export-report", json={"path": detail["file_path"], "content": APPROVED})
    assert blocked.status_code == 403
    assert list(escape_dir.iterdir()) == []

    # Symlink planted inside exports/<folder>/<manifest> -> .env must also be rejected (403).
    exports_link.unlink()
    target_dir = tmp_path / "artifacts" / slug / "exports" / "doc-v1-export"
    target_dir.mkdir(parents=True)
    secret = tmp_path / ".env"
    (target_dir / "doc.export.json").symlink_to(secret)
    blocked_manifest = client.post("/api/fs/export-report", json={"path": detail["file_path"], "content": APPROVED})
    assert blocked_manifest.status_code == 403
    assert secret.read_text(encoding="utf-8") == "SECRET=1\n"


def test_published_artifact_export_with_embedded_image_under_locked_root(client, tmp_path, monkeypatch):
    import base64
    import io

    from hermes_cli.artifacts import ArtifactStore

    image_mod = pytest.importorskip("PIL.Image")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(report_export, "_documents_python", lambda: None)
    locked_root = tmp_path / "locked_workspace"
    locked_root.mkdir()
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(locked_root))

    buf = io.BytesIO()
    image_mod.new("RGB", (4, 4), color=(12, 34, 56)).save(buf, format="PNG")
    tiny_png = buf.getvalue()
    md_with_img = "# Chart Report\n\n![chart](chart.png)\n\nMetric rose 18%.[1]\n\n## Sources\n\n[1] https://example.org/metrics — Metrics\n"
    store = ArtifactStore(hermes_home=tmp_path)
    detail, _ = store.publish(
        title="Chart Report",
        kind="markdown",
        entry_file="doc.md",
        files=[
            {"as": "doc.md", "content": md_with_img},
            {"as": "chart.png", "content_base64": base64.b64encode(tiny_png).decode("ascii")},
        ],
    )
    slug = detail["slug"]
    version_dir = (tmp_path / "artifacts" / slug / "versions" / "v1").resolve()
    before_entries = sorted(p.name for p in version_dir.iterdir())

    resp = client.post("/api/fs/export-report", json={"path": detail["file_path"], "content": md_with_img})
    assert resp.status_code == 200, resp.text
    out_dir = Path(resp.json()["out_dir"]).resolve()
    assert out_dir == (tmp_path / "artifacts" / slug / "exports" / "doc-v1-export").resolve()
    assert (out_dir / "chart.png").read_bytes() == tiny_png
    assert sorted(p.name for p in version_dir.iterdir()) == before_entries
