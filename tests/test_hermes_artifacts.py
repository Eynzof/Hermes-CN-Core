"""Behavior contracts for hermes_cli.artifacts (storage, versions, FTS5, Track 1 scanner, CLI)."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli.artifacts import (
    ArtifactEditConflictError,
    ArtifactNotFoundError,
    ArtifactPathError,
    ArtifactStore,
    ArtifactVersionConflictError,
    scan_state_db,
)


def _seed_state_db(db_path: Path, sessions: list[dict], messages: list[dict]) -> None:
    """Create a minimal state.db matching Hermes sessions/messages columns."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT 'cli',
                started_at REAL NOT NULL DEFAULT 1700000000.0,
                cwd TEXT,
                title TEXT,
                profile_name TEXT
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                tool_calls TEXT,
                tool_name TEXT,
                timestamp REAL NOT NULL DEFAULT 1700000001.0
            );
            """
        )
        for sess in sessions:
            conn.execute(
                "INSERT INTO sessions (id, source, started_at, cwd, title, profile_name) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    sess["id"],
                    sess.get("source", "cli"),
                    sess.get("started_at", 1700000000.0),
                    sess.get("cwd"),
                    sess.get("title"),
                    sess.get("profile_name"),
                ),
            )
        for msg in messages:
            conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_calls, tool_name, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    msg["session_id"],
                    msg["role"],
                    msg.get("content"),
                    json.dumps(msg["tool_calls"]) if msg.get("tool_calls") is not None else None,
                    msg.get("tool_name"),
                    msg.get("timestamp", 1700000001.0),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_publish_multifile_page_extracts_meta_and_versions_immutably(tmp_path):
    store = ArtifactStore(hermes_home=tmp_path)
    html_v1 = (
        '<!doctype html><html><head>'
        '<meta name="hermes:search" content="Q4 revenue dashboard with interactive charts">'
        '</head><body><h1>V1</h1><script src="./app.js"></script></body></html>'
    )
    detail_v1, created = store.publish(
        title="Q4 Dashboard",
        kind="page",
        project="finance",
        icon="chart",
        files=[
            {"as": "index.html", "content": html_v1},
            {"as": "app.js", "content": "console.log('v1');"},
            {"as": "old.css", "content": "body { color: black; }"},
        ],
    )
    assert created is True
    assert detail_v1["current_version"] == 1
    assert detail_v1["version_count"] == 1
    assert detail_v1["entry_file"] == "index.html"
    assert detail_v1["file_count"] == 3
    assert detail_v1["summary"] == "Q4 revenue dashboard with interactive charts"
    slug = detail_v1["slug"]

    # Patch mode keeps untouched files, removes listed files, and adds/updates new files.
    detail_v2, created2 = store.publish(
        slug=slug,
        base_version=1,
        title="Q4 Dashboard v2",
        kind="page",
        mode="patch",
        remove=["old.css"],
        files=[{"as": "app.js", "content": "console.log('v2');"}],
        label="drop old css",
    )
    assert created2 is False
    assert detail_v2["current_version"] == 2
    assert detail_v2["version_count"] == 2
    v2_paths = {f["path"] for f in detail_v2["current_files"]}
    assert v2_paths == {"index.html", "app.js"}

    # v1 remains strictly immutable on disk.
    v1_app = store.read_content(slug, 1, "app.js")
    v2_app = store.read_content(slug, 2, "app.js")
    assert v1_app["content"] == "console.log('v1');"
    assert v2_app["content"] == "console.log('v2');"
    assert store.read_content(slug, 1, "old.css")["content"] == "body { color: black; }"

    # Replace mode drops all prior files not listed in the new version.
    html_v3 = (
        '<html><head><meta name="claude:search" content="Standalone report summary"></head>'
        '<body>Only HTML</body></html>'
    )
    detail_v3, _ = store.publish(
        slug=slug,
        base_version=2,
        title="Q4 Standalone",
        kind="page",
        mode="replace",
        content=html_v3,
    )
    assert detail_v3["current_version"] == 3
    assert [f["path"] for f in detail_v3["current_files"]] == ["index.html"]
    assert detail_v3["summary"] == "Standalone report summary"


def test_optimistic_lock_and_deko_edit_version_rollback(tmp_path):
    store = ArtifactStore(hermes_home=tmp_path)
    detail, _ = store.publish(
        title="Deck",
        kind="slides",
        content="# Slide 1\n\nAlpha\n\n---\n\n# Slide 2\n\nBeta\nAlpha\n",
    )
    slug = detail["slug"]
    assert detail["entry_file"] == "slides.md"

    # Wrong base_version raises 409 conflict carrying current_version.
    with pytest.raises(ArtifactVersionConflictError) as exc_info:
        store.publish(slug=slug, base_version=99, title="Deck", kind="slides", content="x")
    assert exc_info.value.current_version == 1

    with pytest.raises(ArtifactVersionConflictError) as edit_conflict:
        store.edit_version(slug=slug, base_version=2, edits=[{"old_text": "Beta", "new_text": "Gamma"}])
    assert edit_conflict.value.current_version == 1

    # Ambiguous old_text (appears twice) must roll back completely (422).
    with pytest.raises(ArtifactEditConflictError):
        store.edit_version(
            slug=slug,
            base_version=1,
            edits=[
                {"old_text": "Beta", "new_text": "BetaUpdated"},
                {"old_text": "Alpha", "new_text": "AlphaOnce"},
            ],
        )
    assert store.get_detail(slug)["current_version"] == 1
    assert "BetaUpdated" not in store.read_content(slug, 1)["content"]

    # Missing old_text also fails cleanly without writing v2.
    with pytest.raises(ArtifactEditConflictError):
        store.edit_version(slug=slug, base_version=1, edits=[{"old_text": "NonExistent", "new_text": "X"}])
    assert store.get_detail(slug)["current_version"] == 1

    # Exact unique edits produce immutable v2.
    updated = store.edit_version(
        slug=slug,
        base_version=1,
        edits=[
            {"old_text": "# Slide 2\n\nBeta", "new_text": "# Slide 2\n\nGamma\n\nNote: explain Q4 growth"},
        ],
        label="speaker notes",
    )
    assert updated["current_version"] == 2
    assert "Note: explain Q4 growth" in store.read_content(slug, 2)["content"]
    assert "Beta" in store.read_content(slug, 1)["content"]


def test_path_traversal_rejected_and_binary_base64_roundtrip(tmp_path):
    store = ArtifactStore(hermes_home=tmp_path)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    detail, _ = store.publish(
        title="Logo",
        kind="image",
        entry_file="logo.png",
        content_base64=base64.b64encode(png_bytes).decode("ascii"),
    )
    content = store.read_content(detail["slug"], 1)
    assert content["encoding"] == "base64"
    assert base64.b64decode(content["content"]) == png_bytes

    for bad_path in ("../escape.txt", "/etc/passwd", "a\\..\\b.txt", "nested/../../x"):
        with pytest.raises(ArtifactPathError):
            store.publish(
                title="Bad",
                kind="page",
                files=[{"as": bad_path, "content": "nope"}],
            )
        with pytest.raises(ArtifactPathError):
            store.resolve_file(detail["slug"], 1, bad_path)


def test_fts5_search_and_corrupt_index_rebuild(tmp_path):
    store = ArtifactStore(hermes_home=tmp_path)
    a1, _ = store.publish(
        title="财报可视化大屏",
        kind="page",
        project="finance-cn",
        content="<html><head><meta name='hermes:search' content='季度营收与毛利率对比图表'></head><body>季度营收分析</body></html>",
    )
    a2, _ = store.publish(
        title="Architecture RFC",
        kind="markdown",
        project="platform",
        content="# Distributed Cache\n\nConsistent hashing ring design.",
    )

    # English FTS5 search
    res_en = store.list_artifacts(q="Consistent hashing")
    assert [item["slug"] for item in res_en["items"]] == [a2["slug"]]

    # Chinese search
    res_zh = store.list_artifacts(q="毛利率")
    assert [item["slug"] for item in res_zh["items"]] == [a1["slug"]]

    # Corrupt index.db on disk and verify full rebuild from disk manifest.json
    index_db = tmp_path / "artifacts" / "index.db"
    index_db.write_bytes(b"not a valid sqlite database!!!")
    rebuilt = store.reindex(full=True)
    assert rebuilt["indexed_artifacts"] >= 2
    listed = store.list_artifacts()
    slugs = {item["slug"] for item in listed["items"]}
    assert {a1["slug"], a2["slug"]}.issubset(slugs)
    assert set(listed["projects"]) == {"finance-cn", "platform"}


def test_track1_bilingual_scanner_readonly_and_noise_filtering(tmp_path):
    work = tmp_path / "workspace"
    work.mkdir()
    chart_svg = work / "sales_chart.svg"
    chart_svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    zh_report = work / "季度总结.html"
    zh_report.write_text(
        "<html><head><meta name='hermes:search' content='中文报告自动提取摘要'></head><body>报告</body></html>",
        encoding="utf-8",
    )
    tool_md = work / "design.md"
    tool_md.write_text("# Design Doc\n", encoding="utf-8")
    media_png = work / "poster.png"
    media_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 12)

    # Noise files that must be ignored
    wheel_file = work / "pkg-1.0.0-py3-none-any.whl"
    wheel_file.write_bytes(b"PK\x03\x04")
    nm_dir = work / "node_modules" / "foo"
    nm_dir.mkdir(parents=True)
    nm_js = nm_dir / "index.js"
    nm_js.write_text("module.exports = 1;", encoding="utf-8")
    env_file = work / ".env"
    env_file.write_text("SECRET=123\n", encoding="utf-8")

    db_path = tmp_path / "state.db"
    _seed_state_db(
        db_path,
        sessions=[{"id": "sess-1", "cwd": str(work), "title": "Q4 Review"}],
        messages=[
            {
                "session_id": "sess-1",
                "role": "assistant",
                "content": "Writing the design doc now.",
                "tool_calls": [
                    {
                        "id": "tc-1",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "design.md", "content": "# Design Doc\n"}),
                        },
                    }
                ],
            },
            {
                "session_id": "sess-1",
                "role": "assistant",
                "content": (
                    f"已保存到 `{zh_report}`，同时 generated `{chart_svg}`。\n"
                    f"MEDIA:{media_png}\n"
                    f"参考在线演示：[部署预览](https://demo.example.org/q4-report)\n"
                    f"Built wheel saved to `{wheel_file}` and wrote `{nm_js}` and `{env_file}`."
                ),
            },
        ],
    )
    before_bytes = db_path.read_bytes()

    store = ArtifactStore(hermes_home=tmp_path)
    stats = scan_state_db(store, full=False)
    assert stats["scanned_sessions"] == 1
    assert stats["indexed_artifacts"] >= 5

    # state.db must never be mutated (read-only guarantee).
    assert db_path.read_bytes() == before_bytes

    listed = store.list_artifacts(source="auto")
    items = listed["items"]
    paths = {item["file_path"] for item in items if item["file_path"]}
    urls = {item["url"] for item in items if item["url"]}
    assert str(tool_md.resolve()) in paths
    assert str(zh_report.resolve()) in paths
    assert str(chart_svg.resolve()) in paths
    assert str(media_png.resolve()) in paths
    assert "https://demo.example.org/q4-report" in urls
    assert str(wheel_file.resolve()) not in paths
    assert str(nm_js.resolve()) not in paths
    assert str(env_file.resolve()) not in paths

    zh_item = next(i for i in items if i["file_path"] == str(zh_report.resolve()))
    assert zh_item["kind"] == "page"
    assert zh_item["summary"] == "中文报告自动提取摘要"
    assert zh_item["session_title"] == "Q4 Review"

    # Incremental second run with no new messages scans 0 new items.
    stats2 = scan_state_db(store, full=False)
    assert stats2["scanned_sessions"] == 0


def test_cli_artifact_subcommands_json(tmp_path, monkeypatch, capsys):
    import argparse
    from hermes_cli.subcommands.artifact import build_artifact_parser

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    build_artifact_parser(subparsers)

    # Publish
    args = parser.parse_args(
        [
            "artifact",
            "publish",
            "--title",
            "CLI Deck",
            "--kind",
            "slides",
            "--project",
            "demo",
            "--content",
            "# Hello\n\n---\n\n# World\n",
            "--json",
        ]
    )
    args.func(args)
    created = json.loads(capsys.readouterr().out)
    slug = created["slug"]
    assert created["kind"] == "slides"
    assert created["current_version"] == 1

    # Edit
    args = parser.parse_args(
        [
            "artifact",
            "edit",
            slug,
            "--base-version",
            "1",
            "--old",
            "# World",
            "--new",
            "# Hermes Artifacts",
            "--json",
        ]
    )
    args.func(args)
    edited = json.loads(capsys.readouterr().out)
    assert edited["current_version"] == 2

    # List
    args = parser.parse_args(["artifact", "list", "--project", "demo", "--json"])
    args.func(args)
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1
    assert listed["items"][0]["slug"] == slug

    # Read
    args = parser.parse_args(["artifact", "read", slug, "--json"])
    args.func(args)
    read_res = json.loads(capsys.readouterr().out)
    assert "# Hermes Artifacts" in read_res["content"]

    # Delete removes from store
    ArtifactStore(hermes_home=tmp_path).delete(slug)
    with pytest.raises(ArtifactNotFoundError):
        ArtifactStore(hermes_home=tmp_path).get_detail(slug)


def test_all_frozen_artifact_kinds_and_cli_multifile_and_conflict(tmp_path, monkeypatch, capsys):
    import argparse
    from hermes_cli.subcommands.artifact import build_artifact_parser

    store = ArtifactStore(hermes_home=tmp_path)

    # files (asset.json + attachment), svg (graphic.svg), code (language -> snippet.ts), link
    files_art, _ = store.publish(
        title="Release Assets",
        kind="files",
        files=[
            {"as": "asset.json", "content": '{"items": ["spec.txt"]}'},
            {"as": "spec.txt", "content": "spec body"},
        ],
    )
    assert files_art["entry_file"] == "asset.json"
    assert files_art["file_count"] == 2

    svg_art, _ = store.publish(title="Diagram", kind="svg", content="<svg viewBox='0 0 10 10'></svg>")
    assert svg_art["entry_file"] == "graphic.svg"

    code_art, _ = store.publish(title="Helper", kind="code", language="typescript", content="export const x = 1;\n")
    assert code_art["entry_file"] == "snippet.ts"

    link_art, _ = store.publish(title="Live Site", kind="link", url="https://docs.example.org/app")
    assert link_art["url"] == "https://docs.example.org/app"
    assert store.read_content(link_art["slug"], 1)["content"] == "https://docs.example.org/app"

    # CLI multi-file publish via --file local:dest + optimistic lock exit code 1
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    local_dir = tmp_path / "src_files"
    local_dir.mkdir()
    html_src = local_dir / "page_src.html"
    html_src.write_text("<html><head><meta name='hermes:search' content='CLI page'></head></html>", encoding="utf-8")
    js_src = local_dir / "main.js"
    js_src.write_text("console.log('ok');", encoding="utf-8")

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    build_artifact_parser(subparsers)

    args = parser.parse_args(
        [
            "artifact",
            "publish",
            "--title",
            "CLI Multi",
            "--kind",
            "page",
            "--file",
            f"{html_src}:index.html",
            "--file",
            f"{js_src}:app.js",
            "--json",
        ]
    )
    args.func(args)
    created = json.loads(capsys.readouterr().out)
    assert created["summary"] == "CLI page"
    assert {f["path"] for f in created["current_files"]} == {"index.html", "app.js"}

    stale_args = parser.parse_args(
        [
            "artifact",
            "edit",
            created["slug"],
            "--base-version",
            "99",
            "--old",
            "CLI page",
            "--new",
            "Updated",
            "--json",
        ]
    )
    with pytest.raises(SystemExit) as exit_info:
        stale_args.func(stale_args)
    assert exit_info.value.code == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload == {"error": "version_conflict", "current_version": 1}


def test_track1_scanner_tool_variants_and_zh_verbs(tmp_path):
    work = tmp_path / "ws"
    work.mkdir()
    patched_py = work / "pipeline.py"
    patched_py.write_text("def run():\n    return 42\n", encoding="utf-8")
    gen_img = work / "hero.webp"
    gen_img.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    tts_mp3 = work / "voice.mp3"
    tts_mp3.write_bytes(b"ID3\x03\x00")
    exported_pdf = work / "quarterly.pdf"
    exported_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    rendered_md = work / "deck.slides.md"
    rendered_md.write_text("# Slide 1\n---\n# Slide 2\n", encoding="utf-8")

    db_path = tmp_path / "state.db"
    _seed_state_db(
        db_path,
        sessions=[{"id": "s-verbs", "cwd": str(work), "title": "Multi Tool Run"}],
        messages=[
            {
                "session_id": "s-verbs",
                "role": "assistant",
                "content": "Patching pipeline and generating media.",
                "tool_calls": [
                    {"function": {"name": "patch", "arguments": json.dumps({"path": "pipeline.py"})}},
                    {"function": {"name": "image_generate", "arguments": json.dumps({"output_path": str(gen_img)})}},
                ],
            },
            {
                "session_id": "s-verbs",
                "role": "tool",
                "tool_name": "text_to_speech",
                "content": json.dumps({"audio_path": str(tts_mp3)}),
            },
            {
                "session_id": "s-verbs",
                "role": "assistant",
                "content": f"已导出到 `{exported_pdf}`，并渲染为 `{rendered_md}`。",
            },
        ],
    )
    store = ArtifactStore(hermes_home=tmp_path)
    scan_state_db(store, full=True)
    by_path = {i["file_path"]: i for i in store.list_artifacts(source="auto")["items"] if i["file_path"]}
    assert by_path[str(patched_py.resolve())]["kind"] == "code"
    assert by_path[str(patched_py.resolve())]["language"] == "python"
    assert by_path[str(gen_img.resolve())]["kind"] == "image"
    assert by_path[str(tts_mp3.resolve())]["kind"] == "files"
    assert by_path[str(exported_pdf.resolve())]["kind"] == "pdf"
    assert by_path[str(rendered_md.resolve())]["kind"] == "slides"


def test_published_artifact_detail_resolves_file_path_without_mutating_manifest(tmp_path):
    store = ArtifactStore(hermes_home=tmp_path)
    detail_v1, _ = store.publish(
        title="Release Report",
        kind="markdown",
        content="# Release Report\n\nSummary body sentence.\n",
    )
    slug = detail_v1["slug"]
    expected_v1 = (tmp_path / "artifacts" / slug / "versions" / "v1" / "doc.md").resolve()
    assert detail_v1["file_path"] == str(expected_v1)

    # manifest.json stays portable (no host-specific absolute file_path persisted).
    manifest_path = tmp_path / "artifacts" / slug / "manifest.json"
    raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert raw_manifest["file_path"] is None

    # Publishing v2 advances resolved file_path to versions/v2 without polluting manifest.json.
    detail_v2, _ = store.publish(
        slug=slug,
        base_version=1,
        title="Release Report",
        kind="markdown",
        content="# Release Report v2\n\nUpdated body sentence.\n",
    )
    expected_v2 = (tmp_path / "artifacts" / slug / "versions" / "v2" / "doc.md").resolve()
    assert detail_v2["file_path"] == str(expected_v2)
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["file_path"] is None

    # A symlink planted at the version entry file must fail closed (file_path -> None).
    secret = tmp_path / ".env"
    secret.write_text("API_KEY=secret\n", encoding="utf-8")
    expected_v2.unlink()
    expected_v2.symlink_to(secret)
    assert store.get_detail(slug)["file_path"] is None


def test_auto_summary_extraction_across_kinds_and_legacy_reindex(tmp_path):
    store = ArtifactStore(hermes_home=tmp_path)

    # 1. Markdown: skips YAML frontmatter, dividers, Note: lines, code fences, and strips markdown symbols.
    md_content = (
        "---\n"
        "title: Architecture Review\n"
        "owner: core-team\n"
        "---\n\n"
        "# Architecture Review\n\n"
        "---\n\n"
        "Note: internal speaker reminder that must not leak\n\n"
        "```python\nprint('ignore code fence')\n```\n\n"
        "- **Latency** dropped `32%` after enabling the [cache](https://example.org/cache).\n"
        "- Throughput doubled on *multi-profile* workloads. Third sentence stays out of summary.\n"
    )
    md_art, _ = store.publish(title="Arch Review", kind="markdown", summary="   ", content=md_content)
    assert md_art["summary"] == (
        "Latency dropped 32% after enabling the cache. "
        "Throughput doubled on multi-profile workloads."
    )
    assert len(md_art["summary"]) <= 140
    assert "owner:" not in md_art["summary"]
    assert "speaker reminder" not in md_art["summary"]
    assert "ignore code fence" not in md_art["summary"]

    # Explicit summary always overrides auto-extraction.
    explicit_md, _ = store.publish(
        title="Explicit MD",
        kind="markdown",
        summary="Curated executive overview.",
        content="# Title\n\nBody text that should not replace explicit summary.\n",
    )
    assert explicit_md["summary"] == "Curated executive overview."

    # 2. Slides: skips frontmatter, --- dividers, and multi-line Note: speaker blocks.
    slides_content = (
        "---\n"
        "theme: night\n"
        "paginate: true\n"
        "---\n\n"
        "# Q4 业绩复盘\n\n"
        "Note: 开场先致谢测试团队\n"
        "补充说明不要出现在卡片摘要里\n\n"
        "---\n\n"
        "## 核心指标\n\n"
        "本季度营收同比增长 32%。毛利率提升至 68%。第三句无需展示。\n\n"
        "Note: 展示右下角趋势图\n"
    )
    slides_art, _ = store.publish(title="Q4 复盘", kind="slides", content=slides_content)
    assert slides_art["summary"] == "本季度营收同比增长 32%。毛利率提升至 68%。"
    assert "开场先致谢" not in slides_art["summary"]
    assert "补充说明" not in slides_art["summary"]

    # 3. Files: JSON entry prioritizes note / description / summary; otherwise concise file overview.
    files_note, _ = store.publish(
        title="Data Pack",
        kind="files",
        files=[
            {"as": "asset.json", "content": json.dumps({"note": "包含 Q4 财务原始数据与图表", "description": "fallback"})},
            {"as": "q4.csv", "content": "a,b\n1,2\n"},
        ],
    )
    assert files_note["summary"] == "包含 Q4 财务原始数据与图表"

    files_desc, _ = store.publish(
        title="Desc Pack",
        kind="files",
        files=[{"as": "asset.json", "content": json.dumps({"description": "Release bundle metadata"})}],
    )
    assert files_desc["summary"] == "Release bundle metadata"

    files_overview, _ = store.publish(
        title="Raw Bundle",
        kind="files",
        files=[
            {"as": "a.csv", "content": "1"},
            {"as": "b.txt", "content": "2"},
            {"as": "c.json", "content": "{}"},
        ],
    )
    assert files_overview["summary"] == "包含 3 个文件：a.csv, b.txt, c.json"

    # 4. SVG: prefers <title>/<desc>, falls back to <text> snippets.
    svg_meta, _ = store.publish(
        title="Arch Diagram",
        kind="svg",
        content=(
            "<svg xmlns='http://www.w3.org/2000/svg'>"
            "<title>请求链路图</title>"
            "<desc>客户端到核心存储的调用关系</desc>"
            "<text>Ignored Fallback</text>"
            "</svg>"
        ),
    )
    assert svg_meta["summary"] == "请求链路图 — 客户端到核心存储的调用关系"

    svg_text, _ = store.publish(
        title="Flow Chart",
        kind="svg",
        content=(
            "<svg xmlns='http://www.w3.org/2000/svg'>"
            "<text>Gateway</text><text>ArtifactStore</text><text><tspan>SQLite</tspan><tspan>FTS5</tspan></text>"
            "</svg>"
        ),
    )
    assert svg_text["summary"] == "Gateway · ArtifactStore · SQLite FTS5"

    # 5. Legacy manifest with null summary & file_path: immediately hydrated on get_detail/list and searchable after reindex.
    legacy_slug = md_art["slug"]
    manifest_path = tmp_path / "artifacts" / legacy_slug / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["summary"] = None
    manifest["file_path"] = None
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Simulate pre-upgrade stale index.db row with NULL summary and file_path.
    conn = sqlite3.connect(str(tmp_path / "artifacts" / "index.db"))
    try:
        conn.execute("UPDATE artifacts SET summary = NULL, file_path = NULL WHERE slug = ?", (legacy_slug,))
        conn.commit()
    finally:
        conn.close()

    # Immediate detail & list hydration before reindex
    hydrated_detail = store.get_detail(legacy_slug)
    assert hydrated_detail["summary"] == md_art["summary"]
    assert hydrated_detail["file_path"] is not None
    listed_before = store.list_artifacts(kinds=["markdown"])
    legacy_row = next(item for item in listed_before["items"] if item["slug"] == legacy_slug)
    assert legacy_row["summary"] == md_art["summary"]
    assert legacy_row["file_path"] == hydrated_detail["file_path"]

    # Full reindex persists auto-extracted summary into index.db + FTS5
    store.reindex(full=True)
    fts_hits = store.list_artifacts(q="multi-profile workloads")
    assert any(item["slug"] == legacy_slug and item["summary"] == md_art["summary"] for item in fts_hits["items"])
