"""In-process 1-call native ``publish_artifact`` tool for desktop sessions."""

from __future__ import annotations

import base64
import errno
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent.file_safety import get_read_block_error
from gateway.session_context import get_session_env
from hermes_cli.artifacts import (
    ARTIFACT_KINDS,
    ArtifactError,
    ArtifactNotFoundError,
    ArtifactPathError,
    ArtifactStore,
    ArtifactValidationError,
    ArtifactVersionConflictError,
    emit_artifact_event,
    infer_artifact_kind,
    validate_rel_path,
)
from hermes_cli.artifacts.store import _is_sensitive_external_path
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_constants import get_hermes_home
from terminal_backends.workspace_paths import (
    _resolve_base_dir,
    _resolve_entry_for_task,
    _resolve_path_for_task,
    _uses_container_paths,
)
from tools.registry import registry, tool_error, tool_result

_MAX_SINGLE_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB
_MAX_VERSION_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MiB


PUBLISH_ARTIFACT_SCHEMA: dict[str, Any] = {
    "name": "publish_artifact",
    "description": (
        "Publish a file or text deliverable directly into the Artifact Library. "
        "It appears immediately in the right-hand Artifacts panel and Artifact Library. "
        "Pass `file_path` (or `files` for multi-file bundles) for an existing file on disk "
        "(including .docx, .pdf, .xlsx, images, HTML, Markdown), OR pass `content` to publish "
        "text directly in one call. Omit `kind` to auto-detect from filename/content. "
        "To publish a new version of an existing artifact, pass `slug` and `base_version`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Display title shown in the Artifact Library.",
            },
            "file_path": {
                "type": "string",
                "description": (
                    "Path to a local file to publish (relative to workspace or absolute; "
                    "supports binary files like .docx/.pdf/.png)."
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "Inline UTF-8 content (Markdown, HTML, SVG, slides, or code) when "
                    "publishing directly without a file on disk."
                ),
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Multiple local file paths to bundle together (e.g. HTML + JS/CSS or "
                    "multi-file assets). Optional `local_path:rel_dest` mapping."
                ),
            },
            "kind": {
                "type": "string",
                "enum": list(ARTIFACT_KINDS),
                "description": "Optional; auto-inferred from file extension or content when omitted.",
            },
            "entry_file": {
                "type": "string",
                "description": "Optional relative filename inside the artifact (e.g. `report.md`, `index.html`).",
            },
            "summary": {
                "type": "string",
                "description": "Optional 1-2 sentence summary for search/cards (auto-extracted when omitted).",
            },
            "project": {
                "type": "string",
                "description": "Optional project/folder tag.",
            },
            "language": {
                "type": "string",
                "description": "Optional code language when `kind` is `code`.",
            },
            "url": {
                "type": "string",
                "description": "External URL when `kind` is `link`.",
            },
            "slug": {
                "type": "string",
                "description": "Existing artifact slug to publish a new version (requires `base_version`).",
            },
            "base_version": {
                "type": "integer",
                "description": "Current version number when updating an existing `slug`.",
            },
            "label": {
                "type": "string",
                "description": "Optional version note (e.g. `v2 polish`).",
            },
        },
        "required": ["title"],
    },
}


def _split_file_spec(spec: str, task_key: str) -> tuple[str, str | None]:
    raw = spec.strip()
    if not raw or "\x00" in raw:
        raise ArtifactValidationError("file path must be a non-empty string")
    colon_idx = raw.rfind(":")
    # Avoid splitting Windows drive prefixes like ``C:\report.docx`` or literal paths containing colons.
    if colon_idx > 1:
        literal = _resolve_entry_for_task(raw, task_key)
        if not (isinstance(literal, Path) and literal.exists()):
            local_str = raw[:colon_idx].strip()
            dest_rel = raw[colon_idx + 1 :].strip()
            if not local_str or not dest_rel:
                raise ArtifactValidationError(f"invalid file mapping spec: {spec!r}")
            return local_str, dest_rel
    return raw, None


def _has_escaping_relative_symlink(raw_local: str, task_key: str) -> bool:
    if not raw_local or raw_local.startswith("~"):
        return False
    candidate = Path(raw_local)
    if candidate.is_absolute():
        return False
    base_dir = _resolve_base_dir(task_key, container_paths=False)
    if not isinstance(base_dir, Path):
        return False
    base_resolved = base_dir.resolve()
    current = base_resolved
    for part in candidate.parts:
        if part in ("", "."):
            continue
        current = current.parent if part == ".." else current / part
        try:
            st = current.lstat()
        except OSError:
            break
        if stat.S_ISLNK(st.st_mode):
            target = current.resolve(strict=False)
            if target != base_resolved and base_resolved not in target.parents:
                return True
    return False


def _read_regular_file_bounded(path: Path, max_bytes: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ArtifactPathError(f"symlinks are not allowed: {path.name}") from exc
        raise ArtifactPathError(f"cannot open file {path.name!r}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ArtifactPathError(f"path is not a regular file: {path.name}")
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise ArtifactValidationError(f"file {path.name!r} exceeds single-file limit of {limit_mb} MB")
    return data


def _read_safe_local_file(raw_local: str, task_key: str, *, running_total: int) -> tuple[bytes, str]:
    if not raw_local or "\x00" in raw_local:
        raise ArtifactValidationError("file path must be a non-empty string")
    if _uses_container_paths(task_key):
        raise ArtifactPathError(
            "publish_artifact cannot read files directly from a remote or container backend; pass inline `content` instead."
        )
    if _has_escaping_relative_symlink(raw_local, task_key):
        raise ArtifactPathError(f"refusing to follow symlink escaping workspace: {raw_local}")

    entry_path = _resolve_entry_for_task(raw_local, task_key)
    resolved_path = _resolve_path_for_task(raw_local, task_key)
    if not isinstance(entry_path, Path) or not isinstance(resolved_path, Path):
        raise ArtifactPathError(
            "publish_artifact only supports local host files; pass inline `content` instead."
        )

    try:
        entry_st = entry_path.lstat()
    except FileNotFoundError as exc:
        raise ArtifactNotFoundError(f"file not found: {raw_local}") from exc
    except OSError as exc:
        raise ArtifactPathError(f"cannot access file {raw_local!r}: {exc}") from exc

    if stat.S_ISLNK(entry_st.st_mode):
        raise ArtifactPathError(f"symlinks cannot be published as artifacts: {raw_local}")
    if not stat.S_ISREG(entry_st.st_mode):
        raise ArtifactPathError(f"path is not a regular file: {raw_local}")

    for candidate in (entry_path, resolved_path):
        if _is_sensitive_external_path(candidate):
            raise ArtifactPathError(f"refusing to publish sensitive file: {raw_local}")
        block_err = get_read_block_error(str(candidate))
        if block_err:
            raise ArtifactPathError(block_err)

    if entry_st.st_size > _MAX_SINGLE_FILE_BYTES:
        limit_mb = _MAX_SINGLE_FILE_BYTES // (1024 * 1024)
        raise ArtifactValidationError(
            f"file {entry_path.name!r} ({entry_st.st_size} bytes) exceeds single-file limit of {limit_mb} MB"
        )
    if running_total + entry_st.st_size > _MAX_VERSION_TOTAL_BYTES:
        limit_mb = _MAX_VERSION_TOTAL_BYTES // (1024 * 1024)
        raise ArtifactValidationError(f"artifact version exceeds total size limit of {limit_mb} MB")

    data = _read_regular_file_bounded(entry_path, _MAX_SINGLE_FILE_BYTES)
    if running_total + len(data) > _MAX_VERSION_TOTAL_BYTES:
        limit_mb = _MAX_VERSION_TOTAL_BYTES // (1024 * 1024)
        raise ArtifactValidationError(f"artifact version exceeds total size limit of {limit_mb} MB")
    return data, entry_path.name


def _collect_disk_files(
    *,
    file_path: str | None,
    files: list[str] | None,
    entry_file: str | None,
    task_key: str,
) -> tuple[list[dict[str, Any]], dict[str, bytes], int]:
    encoded: list[dict[str, Any]] = []
    raw_by_rel: dict[str, bytes] = {}
    total_bytes = 0

    specs: list[tuple[str, str | None]] = []
    if file_path is not None:
        if not isinstance(file_path, str) or not file_path.strip():
            raise ArtifactValidationError("file_path must be a non-empty string")
        dest_override = entry_file.strip() if (isinstance(entry_file, str) and entry_file.strip() and not files) else None
        specs.append((file_path.strip(), dest_override))

    if files is not None:
        if not isinstance(files, list):
            raise ArtifactValidationError("files must be a list of local file path strings")
        for item in files:
            if not isinstance(item, str) or not item.strip():
                raise ArtifactValidationError("each entry in files must be a non-empty string")
            specs.append(_split_file_spec(item, task_key))

    for local_str, dest_rel in specs:
        data, fallback_name = _read_safe_local_file(local_str, task_key, running_total=total_bytes)
        safe_rel = validate_rel_path(dest_rel or fallback_name)
        total_bytes += len(data)
        raw_by_rel[safe_rel] = data
        encoded.append({"as": safe_rel, "content_base64": base64.b64encode(data).decode("ascii")})

    return encoded, raw_by_rel, total_bytes


def _resolve_session_id(session_id: str | None) -> str | None:
    if isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    scoped = (get_session_env("HERMES_SESSION_ID", "") or "").strip()
    return scoped or None


def _lookup_session_title(hermes_home: Path, session_id: str | None) -> str | None:
    if not session_id:
        return None
    state_db = hermes_home / "state.db"
    if not state_db.is_file():
        return None
    uri = f"file:{quote(str(state_db.resolve()), safe='/:')}?mode=ro"
    try:
        conn = connect_tracked(uri, uri=True, tracking_path=state_db, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT title FROM sessions WHERE id = ? LIMIT 1", (session_id,)).fetchone()
        title = row[0] if row else None
        return title.strip() if isinstance(title, str) and title.strip() else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _resolve_kind_and_language(
    *,
    kind: str | None,
    existing: dict[str, Any] | None,
    entry_file: str | None,
    raw_by_rel: dict[str, bytes],
    content: str | None,
    language: str | None,
    url: str | None,
) -> tuple[str, str | None]:
    file_names = list(raw_by_rel.keys()) or None
    if isinstance(kind, str) and kind.strip():
        return infer_artifact_kind(
            kind=kind,
            entry_file=entry_file,
            file_names=file_names,
            content=content,
            language=language,
            url=url,
        )
    if existing is not None:
        return existing["kind"], language if language is not None else existing.get("language")
    entry_bytes = None
    if raw_by_rel:
        key = entry_file if (entry_file and entry_file in raw_by_rel) else next(iter(raw_by_rel))
        entry_bytes = raw_by_rel.get(key)
    return infer_artifact_kind(
        entry_file=entry_file,
        file_names=file_names,
        content=content,
        language=language,
        url=url,
        entry_bytes=entry_bytes,
    )


def publish_artifact_tool(
    title: str,
    *,
    file_path: str | None = None,
    content: str | None = None,
    files: list[str] | None = None,
    kind: str | None = None,
    entry_file: str | None = None,
    summary: str | None = None,
    project: str | None = None,
    language: str | None = None,
    url: str | None = None,
    slug: str | None = None,
    base_version: int | None = None,
    label: str | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
) -> str:
    """Publish a file, multi-file bundle, inline text, or link directly into the Artifact Library."""
    clean_title = title.strip() if isinstance(title, str) else ""
    if not clean_title:
        return tool_error("title must not be empty.")
    if file_path is not None and content is not None and not files:
        return tool_error("Pass either file_path or content, not both.")
    if content is not None and not isinstance(content, str):
        return tool_error("content must be a UTF-8 string.")
    if base_version is not None and (isinstance(base_version, bool) or not isinstance(base_version, int)):
        return tool_error("base_version must be an integer.")
    if file_path is None and not files and content is None and not (isinstance(url, str) and url.strip()):
        return tool_error("Provide at least one of file_path, files, content, or url.")

    task_key = task_id or "default"
    try:
        encoded_files, raw_by_rel, total_bytes = _collect_disk_files(
            file_path=file_path,
            files=files,
            entry_file=entry_file,
            task_key=task_key,
        )
        if content is not None:
            content_bytes = len(content.encode("utf-8"))
            if content_bytes > _MAX_SINGLE_FILE_BYTES:
                limit_mb = _MAX_SINGLE_FILE_BYTES // (1024 * 1024)
                raise ArtifactValidationError(f"inline content exceeds single-file limit of {limit_mb} MB")
            if total_bytes + content_bytes > _MAX_VERSION_TOTAL_BYTES:
                limit_mb = _MAX_VERSION_TOTAL_BYTES // (1024 * 1024)
                raise ArtifactValidationError(f"artifact version exceeds total size limit of {limit_mb} MB")

        hermes_home = Path(get_hermes_home())
        store = ArtifactStore(hermes_home=hermes_home)

        existing: dict[str, Any] | None = None
        if slug:
            try:
                existing = store.get_detail(slug)
            except ArtifactNotFoundError:
                existing = None

        resolved_kind, resolved_lang = _resolve_kind_and_language(
            kind=kind,
            existing=existing,
            entry_file=entry_file,
            raw_by_rel=raw_by_rel,
            content=content,
            language=language,
            url=url,
        )
        effective_session_id = _resolve_session_id(session_id)
        session_title = _lookup_session_title(hermes_home, effective_session_id)

        detail, created = store.publish(
            title=clean_title,
            kind=resolved_kind,
            source="published",
            slug=slug,
            base_version=base_version,
            summary=summary,
            project=project,
            session_id=effective_session_id,
            session_title=session_title,
            label=label,
            entry_file=entry_file,
            content=content,
            files=encoded_files or None,
            language=resolved_lang,
            url=url.strip() if isinstance(url, str) and url.strip() else None,
        )
    except ArtifactVersionConflictError as exc:
        return tool_error(
            str(exc),
            error_type="version_conflict",
            current_version=exc.current_version,
        )
    except (ArtifactError, OSError) as exc:
        return tool_error(str(exc))

    emit_artifact_event("artifact.created" if created else "artifact.updated", detail)
    return tool_result(
        success=True,
        created=bool(created),
        slug=detail["slug"],
        title=detail["title"],
        kind=detail["kind"],
        current_version=detail["current_version"],
        entry_file=detail["entry_file"],
        file_count=detail["file_count"],
        size_bytes=detail["size_bytes"],
        session_id=detail.get("session_id"),
        summary=detail.get("summary"),
    )


def _handle_publish_artifact(args: dict[str, Any], **kw: Any) -> str:
    return publish_artifact_tool(
        title=args.get("title", ""),
        file_path=args.get("file_path"),
        content=args.get("content"),
        files=args.get("files"),
        kind=args.get("kind"),
        entry_file=args.get("entry_file"),
        summary=args.get("summary"),
        project=args.get("project"),
        language=args.get("language"),
        url=args.get("url"),
        slug=args.get("slug"),
        base_version=args.get("base_version"),
        label=args.get("label"),
        task_id=kw.get("task_id"),
        session_id=kw.get("session_id"),
    )


registry.register(
    name="publish_artifact",
    toolset="artifacts",
    schema=PUBLISH_ARTIFACT_SCHEMA,
    handler=_handle_publish_artifact,
    emoji="📦",
)
