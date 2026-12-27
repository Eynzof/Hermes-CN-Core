"""Behavior contracts for the native ``publish_artifact`` tool, CN Desktop hint, and CLI inference (P-197)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hermes_cli.artifacts import ArtifactStore, infer_artifact_kind
from tools.registry import discover_builtin_tools, registry


@pytest.fixture(autouse=True)
def _ensure_artifact_tool_discovered():
    discover_builtin_tools()


def _dispatch(args: dict, **kwargs) -> dict:
    raw = registry.dispatch("publish_artifact", args, **kwargs)
    assert isinstance(raw, str)
    return json.loads(raw)


def _seed_session_db(hermes_home: Path, session_id: str, title: str) -> None:
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT
            )
            """
        )
        conn.execute("INSERT OR REPLACE INTO sessions (id, title) VALUES (?, ?)", (session_id, title))
        conn.commit()
    finally:
        conn.close()


# ── 1. Single-file publish & automatic kind inference ────────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "payload", "expected_kind", "expected_lang"),
    [
        ("application.docx", b"PK\x03\x04fake-docx-binary\x00\xff", "files", None),
        ("budget.xlsx", b"PK\x03\x04fake-xlsx-binary", "files", None),
        ("deck.pptx", b"PK\x03\x04fake-pptx-binary", "files", None),
        ("bundle.zip", b"PK\x03\x04fake-zip-binary", "files", None),
        ("report.md", b"# Report\n\nSummary body.\n", "markdown", None),
        ("talk.slides.md", b"# Slide 1\n\n---\n\n# Slide 2\n", "slides", None),
        ("dashboard.html", b"<!doctype html><html><body>Hi</body></html>", "page", None),
        ("diagram.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><title>Arch</title></svg>", "svg", None),
        ("paper.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", "pdf", None),
        ("chart.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image", None),
        ("worker.py", b"def run():\n    return 42\n", "code", "python"),
    ],
)
def test_single_file_publish_auto_infers_kind_and_preserves_bytes(
    tmp_path, monkeypatch, filename, payload, expected_kind, expected_lang
):
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    src = workspace / filename
    src.write_bytes(payload)

    # Pass relative path to verify `_resolve_path_for_task` against task workspace.
    out = _dispatch({"title": f"Deliverable {filename}", "file_path": filename}, task_id="t-rel", session_id="s-1")
    assert out["success"] is True, out
    assert out["created"] is True
    assert out["kind"] == expected_kind
    assert out["entry_file"] == filename
    assert out["file_count"] == 1
    assert out["size_bytes"] == len(payload)
    assert out["session_id"] == "s-1"

    store = ArtifactStore(hermes_home=home)
    detail = store.get_detail(out["slug"])
    assert detail["kind"] == expected_kind
    assert detail["language"] == expected_lang
    resolved_disk, _, size_bytes, _, _ = store.resolve_file(out["slug"], 1, filename)
    assert size_bytes == len(payload)
    assert resolved_disk.read_bytes() == payload


# ── 2. Inline content & URL 1-call publish ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("args", "expected_kind", "expected_entry"),
    [
        ({"title": "Notes", "content": "# Heading\n\nBody text.\n"}, "markdown", "doc.md"),
        ({"title": "App", "content": "<!doctype html><html><body>Demo</body></html>"}, "page", "index.html"),
        ({"title": "Icon", "content": "<svg viewBox='0 0 10 10'></svg>"}, "svg", "graphic.svg"),
        ({"title": "Pitch", "content": "<!-- aspect: 16:9 -->\n# Slide 1\n"}, "slides", "slides.md"),
        ({"title": "Helper", "content": "export const x = 1;\n", "language": "typescript"}, "code", "snippet.ts"),
        ({"title": "Docs", "url": "https://example.org/spec"}, "link", "link.txt"),
    ],
)
def test_inline_content_and_url_single_call_publish(tmp_path, monkeypatch, args, expected_kind, expected_entry):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    out = _dispatch(args, session_id="sess-inline")
    assert out["success"] is True, out
    assert out["created"] is True
    assert out["kind"] == expected_kind
    assert out["entry_file"] == expected_entry

    store = ArtifactStore(hermes_home=home)
    detail = store.get_detail(out["slug"])
    assert detail["kind"] == expected_kind
    if "url" in args:
        assert detail["url"] == args["url"]


# ── 3. Multi-file bundling ───────────────────────────────────────────────────────────────────


def test_multifile_bundle_with_rel_dest_mapping(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "ws"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    (workspace / "page_src.html").write_text("<html><body><script src='app.js'></script></body></html>", encoding="utf-8")
    (workspace / "bundle.js").write_text("console.log('ready');\n", encoding="utf-8")
    (workspace / "theme.css").write_text("body { margin: 0; }\n", encoding="utf-8")

    out = _dispatch(
        {
            "title": "Interactive Report",
            "files": [
                "theme.css",
                "page_src.html:index.html",
                f"{workspace / 'bundle.js'}:app.js",
            ],
        },
        task_id="t-multi",
        session_id="sess-multi",
    )
    assert out["success"] is True, out
    assert out["kind"] == "page"
    assert out["entry_file"] == "index.html"
    assert out["file_count"] == 3

    store = ArtifactStore(hermes_home=home)
    detail = store.get_detail(out["slug"])
    assert {f["path"] for f in detail["current_files"]} == {"index.html", "app.js", "theme.css"}


# ── 4. Optimistic-lock versioning ────────────────────────────────────────────────────────────


def test_version_update_optimistic_lock_and_conflict(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    v1 = _dispatch({"title": "Spec", "content": "# V1\n\nInitial draft.\n", "kind": "slides"})
    assert v1["success"] is True
    assert v1["current_version"] == 1
    slug = v1["slug"]

    # Stale base_version returns structured version_conflict with current_version.
    conflict = _dispatch({"title": "Spec", "slug": slug, "base_version": 99, "content": "# Stale"})
    assert "error" in conflict
    assert conflict["error_type"] == "version_conflict"
    assert conflict["current_version"] == 1

    # Updating without explicit kind preserves existing kind ("slides").
    v2 = _dispatch(
        {
            "title": "Spec v2",
            "slug": slug,
            "base_version": 1,
            "content": "# V2\n\nRevised draft.\n",
            "label": "v2 polish",
        }
    )
    assert v2["success"] is True, v2
    assert v2["created"] is False
    assert v2["current_version"] == 2
    assert v2["kind"] == "slides"

    store = ArtifactStore(hermes_home=home)
    assert store.read_content(slug, 1)["content"] == "# V1\n\nInitial draft.\n"
    assert store.read_content(slug, 2)["content"] == "# V2\n\nRevised draft.\n"


# ── 5. Automatic session_id binding + best-effort session_title ──────────────────────────────


def test_binds_session_id_and_resolves_session_title_from_state_db(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    _seed_session_db(home, "20261228_021501_abc123", "Quarterly Review Prep")

    out = _dispatch(
        {"title": "Summary", "content": "# Executive Summary\n\nRevenue grew 20%.\n"},
        session_id="20261228_021501_abc123",
    )
    assert out["success"] is True
    assert out["session_id"] == "20261228_021501_abc123"

    store = ArtifactStore(hermes_home=home)
    detail = store.get_detail(out["slug"])
    assert detail["session_id"] == "20261228_021501_abc123"
    assert detail["session_title"] == "Quarterly Review Prep"


# ── 6. Multi-profile get_hermes_home() isolation ─────────────────────────────────────────────


def test_dynamic_hermes_home_isolates_profiles(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home_a = tmp_path / "profiles" / "alpha"
    home_b = tmp_path / "profiles" / "beta"
    home_a.mkdir(parents=True)
    home_b.mkdir(parents=True)

    monkeypatch.setenv("HERMES_HOME", str(home_a))
    res_a = _dispatch({"title": "Alpha Doc", "content": "Alpha body"})
    assert res_a["success"] is True

    token = set_hermes_home_override(home_b)
    try:
        res_b = _dispatch({"title": "Beta Doc", "content": "Beta body"})
    finally:
        reset_hermes_home_override(token)
    assert res_b["success"] is True

    items_a = ArtifactStore(hermes_home=home_a).list_artifacts()["items"]
    items_b = ArtifactStore(hermes_home=home_b).list_artifacts()["items"]
    assert [item["slug"] for item in items_a] == [res_a["slug"]]
    assert [item["slug"] for item in items_b] == [res_b["slug"]]


# ── 7. Security guards: sensitive files, symlinks, non-regular files ─────────────────────────


@pytest.mark.parametrize(
    "rel_path",
    [
        ".env",
        "auth.json",
        "config.yaml",
        "vault.key",
        ".ssh/id_rsa",
    ],
)
def test_rejects_sensitive_files(tmp_path, monkeypatch, rel_path):
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    target = workspace / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("TOP_SECRET=value\n", encoding="utf-8")

    out = _dispatch({"title": "Leak", "file_path": str(target)})
    assert "error" in out
    assert ArtifactStore(hermes_home=home).list_artifacts()["total"] == 0


def test_rejects_directory_as_non_regular_file(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    folder = workspace / "sub"
    folder.mkdir()

    out = _dispatch({"title": "Dir", "file_path": str(folder)})
    assert "error" in out
    assert "regular file" in out["error"].lower()


@pytest.mark.platforms("posix")
def test_rejects_symlinks_and_escaping_symlink_dirs(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    home.mkdir()
    workspace.mkdir()
    outside.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    real_file = workspace / "real.md"
    real_file.write_text("# Real\n", encoding="utf-8")
    direct_link = workspace / "alias.md"
    direct_link.symlink_to(real_file)

    out_direct = _dispatch({"title": "Link", "file_path": str(direct_link)})
    assert "error" in out_direct
    assert "symlink" in out_direct["error"].lower()

    secret_outside = outside / "secret.txt"
    secret_outside.write_text("outside secret\n", encoding="utf-8")
    escape_dir = workspace / "escape"
    escape_dir.symlink_to(outside, target_is_directory=True)

    out_escape = _dispatch({"title": "Escape", "file_path": "escape/secret.txt"}, task_id="t-esc")
    assert "error" in out_escape
    assert "symlink" in out_escape["error"].lower()


@pytest.mark.platforms("posix")
def test_rejects_fifo_non_regular_file(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    fifo_path = tmp_path / "pipe.fifo"
    os.mkfifo(fifo_path)

    out = _dispatch({"title": "Pipe", "file_path": str(fifo_path)})
    assert "error" in out
    assert "regular file" in out["error"].lower()


# ── 8. Oversized file limits (25 MB single file / 50 MB version total) ───────────────────────


def test_rejects_oversized_single_file_and_version_total(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    # Sparse files test real 25 MiB / 50 MiB limits without allocating RAM or disk blocks.
    too_big = workspace / "huge.bin"
    with too_big.open("wb") as fh:
        fh.truncate(25 * 1024 * 1024 + 1)

    res_single = _dispatch({"title": "Huge", "file_path": str(too_big)})
    assert "error" in res_single
    assert "25 mb" in res_single["error"].lower()

    parts = []
    for idx in range(3):
        part = workspace / f"chunk_{idx}.bin"
        with part.open("wb") as fh:
            fh.truncate(20 * 1024 * 1024)
        parts.append(str(part))

    res_total = _dispatch({"title": "Huge Bundle", "files": parts})
    assert "error" in res_total
    assert "50 mb" in res_total["error"].lower()


# ── 9. WS event broadcast (created/updated + silent degrade) ─────────────────────────────────


def test_emits_contract_valid_ws_events_and_degrades_silently(tmp_path, monkeypatch):
    from tui_gateway import server as gw_server
    from tui_gateway.contracts import registry as contract_registry

    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        gw_server,
        "_broadcast_global_event",
        lambda event_name, payload: emitted.append((event_name, payload)),
    )

    v1 = _dispatch({"title": "Live Card", "content": "# V1"}, session_id="sess-ws")
    assert v1["success"] is True
    assert len(emitted) == 1
    assert emitted[0][0] == "artifact.created"
    assert emitted[0][1]["slug"] == v1["slug"]
    assert emitted[0][1]["session_id"] == "sess-ws"
    contract_registry.check_payload(emitted[0][0], emitted[0][1])

    v2 = _dispatch(
        {"title": "Live Card", "slug": v1["slug"], "base_version": 1, "content": "# V2"},
        session_id="sess-ws",
    )
    assert v2["success"] is True
    assert len(emitted) == 2
    assert emitted[1][0] == "artifact.updated"
    assert emitted[1][1]["current_version"] == 2
    contract_registry.check_payload(emitted[1][0], emitted[1][1])

    # Gateway inactive / raising RuntimeError degrades silently without failing the publish.
    def _boom(_name, _payload):
        raise RuntimeError("gateway inactive")

    monkeypatch.setattr(gw_server, "_broadcast_global_event", _boom)
    v3 = _dispatch(
        {"title": "Live Card", "slug": v1["slug"], "base_version": 2, "content": "# V3"},
        session_id="sess-ws",
    )
    assert v3["success"] is True
    assert v3["current_version"] == 3


# ── 10. Desktop-only toolset exposure, eager availability & skills.disabled immunity ─────────


def test_desktop_session_exposes_publish_artifact_eagerly_even_with_skills_disabled_and_no_env(
    tmp_path, monkeypatch
):
    from agent.agent_init import _load_tools
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from tools import calls as call_path
    from tools import toolsets
    from tools.deferral import is_deferrable_tool_name
    from tui_gateway import server as gw_server

    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text("skills:\n  disabled:\n    - artifacts\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_DESKTOP_UI_TOOLS", raising=False)
    monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)

    # Not in core tools and not deferred.
    assert "publish_artifact" not in toolsets._HERMES_CORE_TOOLS
    assert not is_deferrable_tool_name("publish_artifact", frozenset(DEFAULT_CONFIG["tools"]["tool_search"]["defer"]))
    assert "publish_artifact" in gw_server._TOOL_LIFECYCLE_UI_TOOLS

    # Desktop session gets `artifacts` even with HERMES_DESKTOP unset and skills.disabled=[artifacts].
    desktop_toolsets = gw_server._load_enabled_toolsets("desktop")
    assert desktop_toolsets is not None
    assert "artifacts" in desktop_toolsets

    desktop_agent = SimpleNamespace(
        quiet_mode=True,
        platform="desktop",
        enabled_toolsets=desktop_toolsets,
        disabled_toolsets=None,
    )
    _load_tools(desktop_agent, desktop_toolsets, None)
    desktop_direct = {t["function"]["name"] for t in desktop_agent.tools}
    assert "publish_artifact" in desktop_direct

    # Non-desktop surfaces never carry publish_artifact (direct or via tool_search).
    for non_desktop in ("cli", "tui", "telegram", "discord", "cron", "subagent"):
        assert "publish_artifact" in toolsets.session_platform_tool_drops(non_desktop), non_desktop
        other_agent = SimpleNamespace(
            quiet_mode=True,
            platform=non_desktop,
            enabled_toolsets=["artifacts", "web"],
            disabled_toolsets=None,
        )
        _load_tools(other_agent, ["artifacts", "web"], None)
        found = json.loads(
            call_path.handle_function_call(
                "tool_search",
                {"queries": ["publish artifact library"]},
                enabled_toolsets=other_agent.enabled_toolsets,
                disabled_toolsets=other_agent.disabled_toolsets,
            )
        )
        assert "publish_artifact" not in json.dumps(other_agent.tools)
        assert "publish_artifact" not in json.dumps(found)


# ── 11. CN Desktop PLATFORM_HINTS replacement & upstream Electron zero regression ────────────


def test_cn_desktop_platform_hint_replaces_electron_directives(monkeypatch):
    from agent.prompt_builder import CN_DESKTOP_PLATFORM_HINT, PLATFORM_HINTS
    from agent.system_prompt import _default_platform_hint

    # Upstream Electron (no HERMES_DESKTOP_MANAGED, no CN Desktop client) stays byte-identical.
    monkeypatch.delenv("HERMES_DESKTOP_MANAGED", raising=False)
    with patch("hermes_cli.plugin_session.session_client", return_value=None):
        upstream_hint = _default_platform_hint("desktop")
    assert upstream_hint == PLATFORM_HINTS["desktop"]
    assert "MEDIA:/absolute/path/to/file" in upstream_hint

    # Managed CN Desktop runtime swaps in CN_DESKTOP_PLATFORM_HINT.
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    managed_hint = _default_platform_hint("desktop")
    assert managed_hint == CN_DESKTOP_PLATFORM_HINT
    assert "publish_artifact" in managed_hint
    assert "Never emit `MEDIA:`" in managed_hint
    assert "MEDIA:/absolute/path/to/file" not in managed_hint

    # Unmanaged remote/URL backend serving CN Desktop client also swaps in CN_DESKTOP_PLATFORM_HINT.
    monkeypatch.delenv("HERMES_DESKTOP_MANAGED", raising=False)
    with patch("hermes_cli.plugin_session.session_client", return_value={"name": "hermes-cn-desktop"}):
        client_hint = _default_platform_hint("desktop")
    assert client_hint == CN_DESKTOP_PLATFORM_HINT


# ── 12. CLI fallback: auto-inferred --kind and HERMES_SESSION_ID fallback ────────────────────


def test_cli_publish_infers_kind_and_falls_back_to_env_session_id(tmp_path, monkeypatch, capsys):
    from hermes_cli.subcommands.artifact import build_artifact_parser

    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_ID", "cli-env-sess-42")

    docx_file = tmp_path / "memo.docx"
    docx_file.write_bytes(b"PK\x03\x04cli-docx-bytes")
    md_file = tmp_path / "notes.md"
    md_file.write_text("# Notes\n\nBody.\n", encoding="utf-8")

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    build_artifact_parser(subparsers)

    # Omit --kind and --session-id for .docx -> kind=files, session_id=HERMES_SESSION_ID
    args_docx = parser.parse_args(
        ["artifact", "publish", "--title", "Memo Docx", "--file", str(docx_file), "--json"]
    )
    args_docx.func(args_docx)
    docx_res = json.loads(capsys.readouterr().out)
    assert docx_res["kind"] == "files"
    assert docx_res["entry_file"] == "memo.docx"
    assert docx_res["session_id"] == "cli-env-sess-42"

    # Omit --kind for .md -> kind=markdown
    args_md = parser.parse_args(
        ["artifact", "publish", "--title", "Notes MD", "--file", str(md_file), "--json"]
    )
    args_md.func(args_md)
    md_res = json.loads(capsys.readouterr().out)
    assert md_res["kind"] == "markdown"
    assert md_res["session_id"] == "cli-env-sess-42"

    # Verify direct helper contract for asset.json vs generic json
    assert infer_artifact_kind(file_names=["asset.json"]) == ("files", None)
    assert infer_artifact_kind(file_names=["config.json"]) == ("code", "json")
