"""Track 1 bilingual incremental scanner over ``state.db`` (strictly read-only).

Detects artifacts from existing session history without modifying ``state.db``:
  1. Structured tool calls (``write_file``, ``patch``, ``image_generate``, ``text_to_speech``)
  2. ``MEDIA:`` tags, Markdown images, and meaningful external links
  3. Bilingual EN/ZH creation verbs paired with recognized artifact file extensions
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from hermes_cli.sqlite_safe_read import connect_tracked

from .models import (
    extract_html_search_summary,
    generate_auto_slug,
    guess_mime_type,
    is_text_mime,
    sha256_bytes,
    utc_now_iso,
)
from .store import ArtifactStore, _is_sensitive_external_path

_log = logging.getLogger(__name__)

_CURSOR_KEY = "state_db_messages"
_BATCH_SIZE = 500
_MAX_SCAN_TEXT_BYTES = 2 * 1024 * 1024

_TOOL_PATH_KEYS: dict[str, tuple[str, ...]] = {
    "write_file": ("path", "file_path", "target_file"),
    "patch": ("path", "file_path", "target_file"),
    "image_generate": ("output_path", "path", "file_path", "image_path"),
    "generate_image": ("output_path", "path", "file_path", "image_path"),
    "text_to_speech": ("output_path", "path", "file_path", "audio_path"),
    "tts": ("output_path", "path", "file_path", "audio_path"),
}

_EXT_TO_KIND: dict[str, str] = {
    ".html": "page",
    ".htm": "page",
    ".md": "markdown",
    ".markdown": "markdown",
    ".svg": "svg",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".gif": "image",
    ".bmp": "image",
    ".pdf": "pdf",
    ".docx": "files",
    ".xlsx": "files",
    ".pptx": "files",
    ".csv": "files",
    ".zip": "files",
    ".mp3": "files",
    ".wav": "files",
    ".ogg": "files",
    ".m4a": "files",
    ".mp4": "files",
    ".webm": "files",
    ".py": "code",
    ".ts": "code",
    ".tsx": "code",
    ".js": "code",
    ".jsx": "code",
    ".rs": "code",
    ".go": "code",
    ".sql": "code",
    ".json": "code",
    ".yaml": "code",
    ".yml": "code",
    ".sh": "code",
    ".css": "code",
}

_EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".rs": "rust",
    ".go": "go",
    ".sql": "sql",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".sh": "bash",
    ".css": "css",
}

_KIND_TO_ICON: dict[str, str] = {
    "page": "globe",
    "markdown": "doc",
    "slides": "slides",
    "files": "file",
    "svg": "image",
    "code": "code",
    "image": "image",
    "pdf": "document",
    "link": "link",
}

_NOISE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".whl",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".o",
        ".a",
        ".lock",
        ".log",
        ".tmp",
        ".bak",
        ".swp",
        ".ds_store",
    }
)

_NOISE_BASENAMES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "cargo.lock",
        "poetry.lock",
        ".ds_store",
    }
)

_NOISE_DIR_PARTS: frozenset[str] = frozenset(
    {
        "node_modules",
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "site-packages",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "wheels",
        "pip-wheel-metadata",
    }
)

_NOISE_LINK_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "w3.org",
        "www.w3.org",
        "schemas.openxmlformats.org",
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
    }
)

_MEDIA_TAG_RE = re.compile(r"(?m)^\s*MEDIA:\s*([^\r\n]+?)\s*$")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]{1,120})\]\((https?://[^)\s]+)\)")

_EN_VERBS = r"(?:created|wrote|saved|generated|exported|rendered|produced)"
_ZH_VERBS = r"(?:已保存|保存到|写入|已生成|生成了|导出到|输出到|创建了|渲染为)"
_PATH_CAPTURE = (
    r"(?:`([^`\r\n]+)`|"
    r'"([^"\r\n]+)"|'
    r"'([^'\r\n]+)'|"
    r"((?:[A-Za-z]:[\\/]|/|~/)[^\s,;()\"'`<>，。；（）【】]+|"
    r"[A-Za-z0-9_.\u4e00-\u9fff/-]+\.[A-Za-z0-9]{1,8}))"
)
_BILINGUAL_VERB_RE = re.compile(
    rf"(?:(?i:\b{_EN_VERBS}\b)|{_ZH_VERBS})[^\n`\"']{{0,48}}?{_PATH_CAPTURE}"
)


def _sqlite_ro_uri(db_path: Path) -> str:
    encoded = quote(str(db_path.resolve()), safe="/:")
    return f"file:{encoded}?mode=ro"


def _ts_to_iso(value: Any) -> str:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc_now_iso()


def _is_noise_path(path: Path, artifacts_root: Path) -> bool:
    name_lower = path.name.lower()
    if name_lower in _NOISE_BASENAMES or path.suffix.lower() in _NOISE_SUFFIXES:
        return True
    for part in path.parts:
        low = part.lower()
        if low in _NOISE_DIR_PARTS or low.endswith(".dist-info") or low.endswith(".egg-info"):
            return True
    try:
        resolved = path.resolve()
        art_root = artifacts_root.resolve()
        if resolved == art_root or art_root in resolved.parents:
            return True
    except OSError:
        return True
    return _is_sensitive_external_path(path)


def _classify_path(path: Path) -> tuple[str, str | None] | None:
    suffix = path.suffix.lower()
    kind = _EXT_TO_KIND.get(suffix)
    if kind is None:
        return None
    name_lower = path.name.lower()
    if kind == "markdown" and (name_lower == "slides.md" or name_lower.endswith(".slides.md")):
        return "slides", None
    return kind, _EXT_TO_LANGUAGE.get(suffix) if kind == "code" else None


def _resolve_candidate_path(raw: str, cwd: str | None) -> Path | None:
    cleaned = raw.strip().strip("`\"'.,;:()[]<>，。；")
    if not cleaned or cleaned.startswith(("http://", "https://", "data:", "mailto:")):
        return None
    if "\x00" in cleaned:
        return None
    candidate = Path(os.path.expanduser(cleaned))
    if not candidate.is_absolute():
        if not cwd:
            return None
        candidate = Path(cwd) / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (FileNotFoundError, OSError):
        return None
    return resolved if resolved.is_file() else None


def _extract_tool_call_paths(tool_calls_raw: str | None, tool_name: str | None, content: str | None) -> list[str]:
    paths: list[str] = []
    if tool_calls_raw:
        try:
            parsed = json.loads(tool_calls_raw)
        except json.JSONDecodeError:
            parsed = []
        if isinstance(parsed, list):
            for call in parsed:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                name = str(fn.get("name") or "").strip().lower()
                keys = _TOOL_PATH_KEYS.get(name)
                if not keys:
                    continue
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                if isinstance(args, dict):
                    for key in keys:
                        val = args.get(key)
                        if isinstance(val, str) and val.strip():
                            paths.append(val.strip())
    if tool_name and tool_name.strip().lower() in _TOOL_PATH_KEYS and content:
        try:
            parsed_result = json.loads(content)
        except json.JSONDecodeError:
            parsed_result = None
        if isinstance(parsed_result, dict):
            for key in _TOOL_PATH_KEYS[tool_name.strip().lower()]:
                val = parsed_result.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
    return paths


def _extract_text_candidates(content: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Return ``(local_path_candidates, [(title, url), ...])`` from message text."""
    local_paths: list[str] = []
    links: list[tuple[str, str]] = []

    for match in _MEDIA_TAG_RE.finditer(content):
        local_paths.append(match.group(1).strip())

    for match in _MD_IMAGE_RE.finditer(content):
        target = match.group(2).strip()
        if not target.startswith(("http://", "https://", "data:")):
            local_paths.append(target)

    for match in _BILINGUAL_VERB_RE.finditer(content):
        raw = next((g for g in match.groups() if g), "")
        if raw:
            local_paths.append(raw)

    for match in _MD_LINK_RE.finditer(content):
        title = match.group(1).strip()
        url = match.group(2).strip()
        if _is_reasonable_link(url):
            links.append((title, url))

    return local_paths, links


def _is_reasonable_link(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in _NOISE_LINK_HOSTS or host.endswith(".local"):
        return False
    return True


def _build_file_artifact_payload(
    *,
    resolved: Path,
    kind: str,
    language: str | None,
    session_id: str,
    session_title: str | None,
    profile_name: str,
    created_at: str,
    overrides: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    slug = generate_auto_slug(f"file:{resolved}")
    st = resolved.stat()
    size_bytes = st.st_size
    mime = guess_mime_type(resolved.name)
    raw = resolved.read_bytes() if size_bytes <= _MAX_SCAN_TEXT_BYTES else b""
    digest = sha256_bytes(raw) if raw else sha256_bytes(f"{resolved}:{size_bytes}:{st.st_mtime_ns}".encode())

    summary_text: str | None = None
    search_body = ""
    if raw and (is_text_mime(mime) or kind in ("page", "markdown", "slides", "svg", "code")):
        decoded = raw.decode("utf-8", errors="replace")
        search_body = decoded[:65536]
        if kind == "page":
            summary_text = extract_html_search_summary(decoded)

    override = overrides.get(slug) or {}
    summary = {
        "slug": slug,
        "title": override.get("title") or resolved.stem or resolved.name,
        "kind": kind,
        "source": "auto",
        "icon": override.get("icon", _KIND_TO_ICON.get(kind)),
        "summary": override.get("summary", summary_text),
        "project": override.get("project"),
        "session_id": session_id,
        "session_title": session_title,
        "profile": profile_name,
        "entry_file": resolved.name,
        "file_path": str(resolved),
        "url": None,
        "language": language,
        "current_version": 1,
        "version_count": 1,
        "size_bytes": size_bytes,
        "file_count": 1,
        "created_at": created_at,
        "updated_at": created_at,
    }
    file_entry = {"path": resolved.name, "mime_type": mime, "size_bytes": size_bytes, "sha256": digest}
    versions = [
        {
            "version": 1,
            "label": "auto-discovered",
            "entry_file": resolved.name,
            "file_count": 1,
            "size_bytes": size_bytes,
            "sha256": digest,
            "created_at": created_at,
            "files": [file_entry],
        }
    ]
    return summary, versions, search_body


def _build_link_artifact_payload(
    *,
    title: str,
    url: str,
    session_id: str,
    session_title: str | None,
    profile_name: str,
    created_at: str,
    overrides: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    slug = generate_auto_slug(f"link:{url}")
    raw = url.encode("utf-8")
    digest = sha256_bytes(raw)
    override = overrides.get(slug) or {}
    summary = {
        "slug": slug,
        "title": override.get("title") or title or url,
        "kind": "link",
        "source": "auto",
        "icon": override.get("icon", "link"),
        "summary": override.get("summary"),
        "project": override.get("project"),
        "session_id": session_id,
        "session_title": session_title,
        "profile": profile_name,
        "entry_file": "link.txt",
        "file_path": None,
        "url": url,
        "language": None,
        "current_version": 1,
        "version_count": 1,
        "size_bytes": len(raw),
        "file_count": 1,
        "created_at": created_at,
        "updated_at": created_at,
    }
    file_entry = {"path": "link.txt", "mime_type": "text/plain", "size_bytes": len(raw), "sha256": digest}
    versions = [
        {
            "version": 1,
            "label": "auto-discovered",
            "entry_file": "link.txt",
            "file_count": 1,
            "size_bytes": len(raw),
            "sha256": digest,
            "created_at": created_at,
            "files": [file_entry],
        }
    ]
    return summary, versions, f"{title}\n{url}"


def _process_message_row(
    row: sqlite3.Row,
    *,
    store: ArtifactStore,
    tombstones: set[str],
    overrides: dict[str, dict[str, Any]],
    seen_slugs: set[str],
) -> None:
    role = str(row["role"] or "")
    if role not in ("assistant", "tool"):
        return
    session_id = str(row["session_id"] or "")
    session_title = row["session_title"]
    cwd = row["cwd"]
    profile_name = row["profile_name"] or store.profile_name
    created_at = _ts_to_iso(row["timestamp"])
    content = str(row["content"] or "")

    candidates = _extract_tool_call_paths(row["tool_calls"], row["tool_name"], content)
    text_paths, links = _extract_text_candidates(content)
    candidates.extend(text_paths)

    for raw_path in candidates:
        resolved = _resolve_candidate_path(raw_path, cwd)
        if resolved is None or _is_noise_path(resolved, store.artifacts_root):
            continue
        classified = _classify_path(resolved)
        if classified is None:
            continue
        kind, language = classified
        slug = generate_auto_slug(f"file:{resolved}")
        if slug in tombstones or slug in seen_slugs:
            continue
        try:
            summary, versions, search_body = _build_file_artifact_payload(
                resolved=resolved,
                kind=kind,
                language=language,
                session_id=session_id,
                session_title=session_title,
                profile_name=profile_name,
                created_at=created_at,
                overrides=overrides,
            )
            store.index.upsert_artifact(summary, versions, search_body=search_body)
            seen_slugs.add(slug)
        except OSError:
            _log.debug("Skipping unreadable auto artifact %s", resolved, exc_info=True)

    for link_title, link_url in links:
        slug = generate_auto_slug(f"link:{link_url}")
        if slug in tombstones or slug in seen_slugs:
            continue
        summary, versions, search_body = _build_link_artifact_payload(
            title=link_title,
            url=link_url,
            session_id=session_id,
            session_title=session_title,
            profile_name=profile_name,
            created_at=created_at,
            overrides=overrides,
        )
        store.index.upsert_artifact(summary, versions, search_body=search_body)
        seen_slugs.add(slug)


def scan_state_db(store: ArtifactStore, *, full: bool = False) -> dict[str, int]:
    """Read-only incremental (or full) scan of ``<HERMES_HOME>/state.db`` messages."""
    state_db = store.hermes_home / "state.db"
    if not state_db.is_file():
        store.index.set_cursor(_CURSOR_KEY, 0, {"state_db_present": False})
        return {"scanned_sessions": 0, "indexed_artifacts": 0}

    last_id = 0 if full else store.index.get_cursor(_CURSOR_KEY)[0]
    tombstones = store.auto_tombstones()
    overrides = store.auto_overrides()
    scanned_sessions: set[str] = set()
    seen_slugs: set[str] = set()
    max_id = last_id

    try:
        conn = connect_tracked(_sqlite_ro_uri(state_db), uri=True, tracking_path=state_db, timeout=2.0)
    except sqlite3.Error:
        _log.warning("Could not open state.db read-only for artifact scan: %s", state_db, exc_info=True)
        return {"scanned_sessions": 0, "indexed_artifacts": 0}

    try:
        conn.row_factory = sqlite3.Row
        while True:
            rows = conn.execute(
                """
                SELECT m.id, m.session_id, m.role, m.content, m.tool_calls, m.tool_name, m.timestamp,
                       s.cwd, s.title AS session_title, s.profile_name
                FROM messages m
                LEFT JOIN sessions s ON s.id = m.session_id
                WHERE m.id > ?
                ORDER BY m.id ASC
                LIMIT ?
                """,
                (max_id, _BATCH_SIZE),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                max_id = max(max_id, int(row["id"]))
                if row["session_id"]:
                    scanned_sessions.add(str(row["session_id"]))
                _process_message_row(
                    row,
                    store=store,
                    tombstones=tombstones,
                    overrides=overrides,
                    seen_slugs=seen_slugs,
                )
    except sqlite3.Error:
        _log.warning("Artifact scan query failed on %s", state_db, exc_info=True)
    finally:
        conn.close()

    store.index.set_cursor(_CURSOR_KEY, max_id, {"state_db_present": True, "full": full})
    return {
        "scanned_sessions": len(scanned_sessions),
        "indexed_artifacts": len(seen_slugs),
    }
