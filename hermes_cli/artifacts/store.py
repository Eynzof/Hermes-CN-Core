"""Disk-backed artifact store with immutable version chains and optimistic locking.

Disk truth layout under ``<HERMES_HOME>/artifacts/``:
  - ``<slug>/manifest.json``
  - ``<slug>/versions/v<N>/<files...>``
  - ``index.db`` (reconstructable SQLite WAL + FTS5 index)
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Any

from agent.file_safety import get_read_block_error
from hermes_constants import get_hermes_home, profile_name_for_home
from utils import atomic_write_bytes, atomic_write_text

from .index import ArtifactIndex
from .models import (
    AUTO_SUMMARY_KINDS,
    ArtifactEditConflictError,
    ArtifactError,
    ArtifactFileEntry,
    ArtifactNotFoundError,
    ArtifactPathError,
    ArtifactValidationError,
    ArtifactVersionConflictError,
    ArtifactVersionSummary,
    default_entry_file,
    extract_auto_summary,
    generate_auto_slug,
    generate_published_slug,
    guess_mime_type,
    is_text_mime,
    sha256_bytes,
    utc_now_iso,
    validate_kind,
    validate_rel_path,
    validate_slug,
    validate_source,
)

_log = logging.getLogger(__name__)

_UNSET: Any = object()
_SLUG_LOCKS_GUARD = threading.Lock()
_SLUG_LOCKS: dict[tuple[str, str], threading.RLock] = {}

_MANIFEST_NAME = "manifest.json"
_AUTO_OVERRIDES_NAME = ".auto_overrides.json"
_AUTO_TOMBSTONES_NAME = ".auto_tombstones.json"
_AUTO_SUMMARY_READ_BYTES = 65536

_extract_auto_summary = extract_auto_summary

_SENSITIVE_FILENAMES: frozenset[str] = frozenset(
    {
        ".env",
        "auth.json",
        "auth.lock",
        "config.yaml",
        "credentials",
        "vault.key",
        "vault.json.enc",
        "state.db",
        "state.db-wal",
        "state.db-shm",
        "index.db",
        "index.db-wal",
        "index.db-shm",
    }
)


def _slug_lock(root: Path, slug: str) -> threading.RLock:
    key = (str(root), slug)
    with _SLUG_LOCKS_GUARD:
        lock = _SLUG_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SLUG_LOCKS[key] = lock
        return lock


def _version_digest(files: list[ArtifactFileEntry]) -> str:
    if len(files) == 1:
        return files[0].sha256
    payload = "\n".join(f"{f.path}:{f.sha256}" for f in sorted(files, key=lambda item: item.path))
    return sha256_bytes(payload.encode("utf-8"))


def _decode_file_bytes(item: dict[str, Any]) -> bytes:
    if item.get("content_base64") is not None:
        try:
            return base64.b64decode(str(item["content_base64"]), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ArtifactValidationError(f"invalid base64 content: {exc}") from exc
    if item.get("content") is not None:
        return str(item["content"]).encode("utf-8")
    raise ArtifactValidationError("file entry requires content or content_base64")


def _extract_search_body(kind: str, entry_file: str, file_bytes: dict[str, bytes]) -> str:
    raw = file_bytes.get(entry_file)
    if raw is None:
        return ""
    mime = guess_mime_type(entry_file)
    if not is_text_mime(mime) and kind not in ("page", "markdown", "slides", "svg", "code", "link"):
        return ""
    return raw.decode("utf-8", errors="replace")[:65536]


def _ensure_within(base: Path, target: Path) -> Path:
    """Resolve *target* and assert it stays inside *base* without symlink escape."""
    base_resolved = base.resolve()
    try:
        rel = target.relative_to(base)
    except ValueError as exc:
        raise ArtifactPathError("path escapes artifact root") from exc
    current = base
    for part in rel.parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise ArtifactPathError("invalid file path") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ArtifactPathError("symlinks inside artifact versions are not allowed")
    resolved = target.resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise ArtifactPathError("resolved path escapes artifact root")
    return resolved


def _is_sensitive_external_path(path: Path) -> bool:
    """Return True if an external disk file must never be exposed via /api/artifacts."""
    if path.name.lower() in _SENSITIVE_FILENAMES:
        return True
    lowered_parts = {p.lower() for p in path.parts}
    if ".ssh" in lowered_parts or ".gnupg" in lowered_parts or ".aws" in lowered_parts:
        return True
    try:
        if get_read_block_error(str(path)):
            return True
    except OSError:
        return True
    return False


class ArtifactStore:
    """Manages published and auto-indexed artifacts for one Hermes profile home."""

    def __init__(self, hermes_home: Path | None = None) -> None:
        self._explicit_home = Path(hermes_home) if hermes_home is not None else None

    @property
    def hermes_home(self) -> Path:
        return self._explicit_home if self._explicit_home is not None else Path(get_hermes_home())

    @property
    def artifacts_root(self) -> Path:
        return self.hermes_home / "artifacts"

    @property
    def profile_name(self) -> str:
        return profile_name_for_home(self.hermes_home) or "default"

    @property
    def index(self) -> ArtifactIndex:
        return ArtifactIndex(self.artifacts_root / "index.db")

    def _slug_dir(self, slug: str) -> Path:
        safe = validate_slug(slug)
        return self.artifacts_root / safe

    def _manifest_path(self, slug: str) -> Path:
        return self._slug_dir(slug) / _MANIFEST_NAME

    def _version_dir(self, slug: str, version: int) -> Path:
        return self._slug_dir(slug) / "versions" / f"v{int(version)}"

    def _read_manifest(self, slug: str) -> dict[str, Any] | None:
        path = self._manifest_path(slug)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            _log.warning("Failed to parse artifact manifest %s", path, exc_info=True)
            return None
        return data if isinstance(data, dict) else None

    def _write_manifest(self, slug: str, manifest: dict[str, Any]) -> None:
        path = self._manifest_path(slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    def _load_json_dict(self, filename: str) -> dict[str, Any]:
        path = self.artifacts_root / filename
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_json_dict(self, filename: str, payload: dict[str, Any]) -> None:
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self.artifacts_root / filename,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )

    def auto_tombstones(self) -> set[str]:
        raw = self._load_json_dict(_AUTO_TOMBSTONES_NAME)
        return {str(k) for k in raw}

    def auto_overrides(self) -> dict[str, dict[str, Any]]:
        raw = self._load_json_dict(_AUTO_OVERRIDES_NAME)
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}

    def _load_version_files_bytes(self, slug: str, version: int, file_entries: list[dict[str, Any]]) -> dict[str, bytes]:
        vdir = self._version_dir(slug, version)
        loaded: dict[str, bytes] = {}
        for entry in file_entries:
            rel = validate_rel_path(str(entry["path"]))
            resolved = _ensure_within(vdir, vdir / rel)
            if resolved.is_file():
                loaded[rel] = resolved.read_bytes()
        return loaded

    def _resolve_published_entry_path(self, slug: str, version: int, entry_file: str) -> str | None:
        """Resolve a published artifact's current entry file on disk if it is a safe regular file."""
        try:
            rel = validate_rel_path(entry_file)
            vdir = self._version_dir(slug, version)
            resolved = _ensure_within(vdir, vdir / rel)
        except (ArtifactPathError, ArtifactValidationError, OSError, RuntimeError):
            return None
        try:
            st = resolved.lstat()
        except OSError:
            return None
        return str(resolved) if stat.S_ISREG(st.st_mode) else None

    def _load_summary_file_bytes(
        self,
        slug: str,
        version: int,
        entry_file: str,
        file_entries: list[dict[str, Any]],
    ) -> dict[str, bytes]:
        """Load bounded entry-file bytes (plus sibling names) for on-demand auto-summary."""
        vdir = self._version_dir(slug, version)
        loaded: dict[str, bytes] = {}
        for entry in file_entries:
            raw_path = entry.get("path")
            if not isinstance(raw_path, str):
                continue
            try:
                loaded[validate_rel_path(raw_path)] = b""
            except ArtifactPathError:
                continue
        try:
            safe_entry = validate_rel_path(entry_file)
            resolved = _ensure_within(vdir, vdir / safe_entry)
            if resolved.is_file():
                with resolved.open("rb") as fh:
                    loaded[safe_entry] = fh.read(_AUTO_SUMMARY_READ_BYTES)
        except (ArtifactPathError, ArtifactValidationError, OSError):
            _log.debug("Auto-summary read skipped for %s v%s %s", slug, version, entry_file)
        return loaded

    def _manifest_to_detail(
        self,
        manifest: dict[str, Any],
        *,
        file_bytes: dict[str, bytes] | None = None,
    ) -> dict[str, Any]:
        versions_raw = list(manifest.get("versions") or [])
        current_version = int(manifest.get("current_version") or len(versions_raw) or 1)
        versions: list[dict[str, Any]] = []
        current_files: list[dict[str, Any]] = []
        for ver in versions_raw:
            versions.append(
                {
                    "version": int(ver["version"]),
                    "label": ver.get("label"),
                    "entry_file": ver["entry_file"],
                    "file_count": int(ver["file_count"]),
                    "size_bytes": int(ver["size_bytes"]),
                    "sha256": ver["sha256"],
                    "created_at": ver["created_at"],
                }
            )
            if int(ver["version"]) == current_version:
                current_files = list(ver.get("files") or [])

        slug = manifest["slug"]
        kind = manifest["kind"]
        source = manifest.get("source", "published")
        entry_file = manifest["entry_file"]

        file_path = manifest.get("file_path")
        if not file_path and source == "published":
            file_path = self._resolve_published_entry_path(slug, current_version, entry_file)

        raw_summary = manifest.get("summary")
        summary = raw_summary.strip() if isinstance(raw_summary, str) and raw_summary.strip() else None
        if summary is None and kind in AUTO_SUMMARY_KINDS:
            summary_bytes = file_bytes
            if summary_bytes is None:
                summary_bytes = self._load_summary_file_bytes(slug, current_version, entry_file, current_files)
            summary = _extract_auto_summary(kind, entry_file, summary_bytes)

        return {
            "slug": slug,
            "title": manifest["title"],
            "kind": kind,
            "source": source,
            "icon": manifest.get("icon"),
            "summary": summary,
            "project": manifest.get("project"),
            "session_id": manifest.get("session_id"),
            "session_title": manifest.get("session_title"),
            "profile": manifest.get("profile") or self.profile_name,
            "entry_file": entry_file,
            "file_path": file_path,
            "url": manifest.get("url"),
            "language": manifest.get("language"),
            "current_version": current_version,
            "version_count": len(versions) or 1,
            "size_bytes": int(manifest.get("size_bytes") or 0),
            "file_count": int(manifest.get("file_count") or len(current_files)),
            "created_at": manifest["created_at"],
            "updated_at": manifest["updated_at"],
            "versions": versions,
            "current_files": current_files,
        }

    def _index_manifest(self, manifest: dict[str, Any], file_bytes: dict[str, bytes] | None = None) -> dict[str, Any]:
        detail = self._manifest_to_detail(manifest, file_bytes=file_bytes)
        versions_raw = list(manifest.get("versions") or [])
        if file_bytes is None:
            current_files = detail["current_files"]
            file_bytes = self._load_version_files_bytes(
                detail["slug"], detail["current_version"], current_files
            )
        search_body = _extract_search_body(detail["kind"], detail["entry_file"], file_bytes)
        summary_row = {k: v for k, v in detail.items() if k not in ("versions", "current_files")}
        self.index.upsert_artifact(
            summary_row,
            versions_raw,
            search_body=search_body,
            content_hash=manifest.get("content_hash"),
        )
        return detail

    def _collect_incoming_files(
        self,
        *,
        kind: str,
        language: str | None,
        entry_file: str | None,
        content: str | None,
        content_base64: str | None,
        files: list[dict[str, Any]] | None,
        url: str | None,
    ) -> tuple[str, dict[str, bytes]]:
        incoming: dict[str, bytes] = {}
        first_file_path: str | None = None
        for item in files or []:
            raw_path = item.get("as") if item.get("as") is not None else item.get("path")
            if raw_path is None:
                raise ArtifactValidationError("each item in files must specify 'as'")
            rel = validate_rel_path(str(raw_path))
            if first_file_path is None:
                first_file_path = rel
            incoming[rel] = _decode_file_bytes(item)

        if entry_file is not None:
            resolved_entry = validate_rel_path(entry_file)
        else:
            default_entry = default_entry_file(kind, language)
            if incoming and default_entry not in incoming and content is None and content_base64 is None:
                resolved_entry = first_file_path or default_entry
            else:
                resolved_entry = default_entry

        if content_base64 is not None:
            incoming[resolved_entry] = _decode_file_bytes({"content_base64": content_base64})
        elif content is not None:
            incoming[resolved_entry] = content.encode("utf-8")
        elif kind == "link" and url and not incoming:
            incoming[resolved_entry] = url.encode("utf-8")

        return resolved_entry, incoming

    def publish(
        self,
        *,
        title: str,
        kind: str = "page",
        source: str = "published",
        slug: str | None = None,
        base_version: int | None = None,
        icon: str | None = None,
        summary: str | None = None,
        project: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        label: str | None = None,
        entry_file: str | None = None,
        content: str | None = None,
        content_base64: str | None = None,
        files: list[dict[str, Any]] | None = None,
        mode: str = "patch",
        remove: list[str] | None = None,
        language: str | None = None,
        url: str | None = None,
        file_path: str | None = None,
        content_hash: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Create a new artifact or publish an immutable next version.

        Returns ``(ArtifactDetail, created)``.
        """
        valid_kind = validate_kind(kind)
        valid_source = validate_source(source)
        if mode not in ("patch", "replace"):
            raise ArtifactValidationError("mode must be 'patch' or 'replace'")
        clean_title = (title or "").strip()
        if not clean_title:
            raise ArtifactValidationError("title must not be empty")

        # Idempotent auto-capture deduplication.
        if valid_source == "auto" and session_id and content_hash:
            existing_slug = self.index.find_auto_dedup(session_id, content_hash)
            if existing_slug is not None:
                detail = self.get_detail(existing_slug)
                return detail, False

        if slug is not None:
            target_slug = validate_slug(slug)
        elif valid_source == "auto":
            seed = f"{session_id or ''}:{content_hash or clean_title}:{entry_file or ''}:{utc_now_iso()}"
            target_slug = generate_auto_slug(seed)
        else:
            target_slug = generate_published_slug()

        with _slug_lock(self.artifacts_root, target_slug):
            existing = self._read_manifest(target_slug)
            if existing is None:
                if base_version is not None and int(base_version) != 0:
                    raise ArtifactVersionConflictError(current_version=0, message="artifact does not exist yet")
                return self._publish_new_locked(
                    target_slug=target_slug,
                    title=clean_title,
                    kind=valid_kind,
                    source=valid_source,
                    icon=icon,
                    summary=summary,
                    project=project,
                    session_id=session_id,
                    session_title=session_title,
                    label=label,
                    entry_file=entry_file,
                    content=content,
                    content_base64=content_base64,
                    files=files,
                    language=language,
                    url=url,
                    file_path=file_path,
                    content_hash=content_hash,
                ), True

            current_ver = int(existing.get("current_version") or 1)
            if base_version is None or int(base_version) != current_ver:
                raise ArtifactVersionConflictError(
                    current_version=current_ver,
                    message=f"version conflict: expected {current_ver}, got {base_version}",
                )
            return self._publish_next_version_locked(
                existing=existing,
                title=clean_title,
                kind=valid_kind,
                icon=icon,
                summary=summary,
                project=project,
                session_id=session_id,
                session_title=session_title,
                label=label,
                entry_file=entry_file,
                content=content,
                content_base64=content_base64,
                files=files,
                mode=mode,
                remove=remove or [],
                language=language,
                url=url,
                file_path=file_path,
                content_hash=content_hash,
            ), False

    def _write_version_files(self, slug: str, version: int, file_map: dict[str, bytes]) -> list[ArtifactFileEntry]:
        if not file_map:
            raise ArtifactValidationError("artifact version must contain at least one file")
        vdir = self._version_dir(slug, version)
        vdir.mkdir(parents=True, exist_ok=True)
        entries: list[ArtifactFileEntry] = []
        for rel in sorted(file_map):
            safe_rel = validate_rel_path(rel)
            target = _ensure_within(vdir, vdir / safe_rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            data = file_map[rel]
            atomic_write_bytes(target, data)
            entries.append(
                ArtifactFileEntry(
                    path=safe_rel,
                    mime_type=guess_mime_type(safe_rel),
                    size_bytes=len(data),
                    sha256=sha256_bytes(data),
                )
            )
        return entries

    def _resolve_summary(
        self,
        *,
        kind: str,
        entry_file: str,
        file_map: dict[str, bytes],
        explicit_summary: str | None,
        fallback_summary: str | None = None,
    ) -> str | None:
        cleaned_explicit = explicit_summary.strip() if isinstance(explicit_summary, str) else ""
        if cleaned_explicit:
            return cleaned_explicit
        cleaned_fallback = fallback_summary.strip() if isinstance(fallback_summary, str) else ""
        if kind == "page":
            extracted = _extract_auto_summary(kind, entry_file, file_map)
            if extracted:
                return extracted
            return cleaned_fallback or None
        if cleaned_fallback:
            return cleaned_fallback
        return _extract_auto_summary(kind, entry_file, file_map)

    def _publish_new_locked(
        self,
        *,
        target_slug: str,
        title: str,
        kind: str,
        source: str,
        icon: str | None,
        summary: str | None,
        project: str | None,
        session_id: str | None,
        session_title: str | None,
        label: str | None,
        entry_file: str | None,
        content: str | None,
        content_base64: str | None,
        files: list[dict[str, Any]] | None,
        language: str | None,
        url: str | None,
        file_path: str | None,
        content_hash: str | None,
    ) -> dict[str, Any]:
        resolved_entry, file_map = self._collect_incoming_files(
            kind=kind,
            language=language,
            entry_file=entry_file,
            content=content,
            content_base64=content_base64,
            files=files,
            url=url,
        )
        now = utc_now_iso()
        entries = self._write_version_files(target_slug, 1, file_map)
        total_bytes = sum(e.size_bytes for e in entries)
        resolved_summary = self._resolve_summary(
            kind=kind, entry_file=resolved_entry, file_map=file_map, explicit_summary=summary
        )
        ver_summary = ArtifactVersionSummary(
            version=1,
            label=label,
            entry_file=resolved_entry,
            file_count=len(entries),
            size_bytes=total_bytes,
            sha256=_version_digest(entries),
            created_at=now,
        )
        manifest: dict[str, Any] = {
            "slug": target_slug,
            "title": title,
            "kind": kind,
            "source": source,
            "icon": icon,
            "summary": resolved_summary,
            "project": project,
            "session_id": session_id,
            "session_title": session_title,
            "profile": self.profile_name,
            "entry_file": resolved_entry,
            "file_path": file_path,
            "url": url,
            "language": language,
            "content_hash": content_hash,
            "current_version": 1,
            "size_bytes": total_bytes,
            "file_count": len(entries),
            "created_at": now,
            "updated_at": now,
            "versions": [{**ver_summary.to_dict(), "files": [e.to_dict() for e in entries]}],
        }
        self._write_manifest(target_slug, manifest)
        return self._index_manifest(manifest, file_map)

    def _publish_next_version_locked(
        self,
        *,
        existing: dict[str, Any],
        title: str,
        kind: str,
        icon: str | None,
        summary: str | None,
        project: str | None,
        session_id: str | None,
        session_title: str | None,
        label: str | None,
        entry_file: str | None,
        content: str | None,
        content_base64: str | None,
        files: list[dict[str, Any]] | None,
        mode: str,
        remove: list[str],
        language: str | None,
        url: str | None,
        file_path: str | None,
        content_hash: str | None,
    ) -> dict[str, Any]:
        slug = existing["slug"]
        prev_ver = int(existing["current_version"])
        next_ver = prev_ver + 1
        prev_versions = list(existing.get("versions") or [])
        prev_meta = next((v for v in prev_versions if int(v["version"]) == prev_ver), prev_versions[-1])

        base_map: dict[str, bytes] = {}
        if mode == "patch":
            base_map = self._load_version_files_bytes(slug, prev_ver, list(prev_meta.get("files") or []))
            for rem in remove:
                base_map.pop(validate_rel_path(rem), None)

        effective_lang = language if language is not None else existing.get("language")
        effective_entry = entry_file or existing.get("entry_file")
        resolved_entry, incoming = self._collect_incoming_files(
            kind=kind,
            language=effective_lang,
            entry_file=effective_entry,
            content=content,
            content_base64=content_base64,
            files=files,
            url=url if url is not None else existing.get("url"),
        )
        merged = {**base_map, **incoming}
        if mode == "replace":
            for rem in remove:
                merged.pop(validate_rel_path(rem), None)

        now = utc_now_iso()
        entries = self._write_version_files(slug, next_ver, merged)
        total_bytes = sum(e.size_bytes for e in entries)
        resolved_summary = self._resolve_summary(
            kind=kind,
            entry_file=resolved_entry,
            file_map=merged,
            explicit_summary=summary,
            fallback_summary=existing.get("summary"),
        )
        ver_summary = ArtifactVersionSummary(
            version=next_ver,
            label=label,
            entry_file=resolved_entry,
            file_count=len(entries),
            size_bytes=total_bytes,
            sha256=_version_digest(entries),
            created_at=now,
        )
        manifest = {
            **existing,
            "title": title,
            "kind": kind,
            "icon": icon if icon is not None else existing.get("icon"),
            "summary": resolved_summary,
            "project": project if project is not None else existing.get("project"),
            "session_id": session_id if session_id is not None else existing.get("session_id"),
            "session_title": session_title if session_title is not None else existing.get("session_title"),
            "entry_file": resolved_entry,
            "file_path": file_path if file_path is not None else existing.get("file_path"),
            "url": url if url is not None else existing.get("url"),
            "language": effective_lang,
            "content_hash": content_hash if content_hash is not None else existing.get("content_hash"),
            "current_version": next_ver,
            "size_bytes": total_bytes,
            "file_count": len(entries),
            "updated_at": now,
            "versions": [*prev_versions, {**ver_summary.to_dict(), "files": [e.to_dict() for e in entries]}],
        }
        self._write_manifest(slug, manifest)
        return self._index_manifest(manifest, merged)

    def edit_version(
        self,
        *,
        slug: str,
        base_version: int,
        edits: list[dict[str, str]],
        path: str | None = None,
        title: str | None = None,
        label: str | None = None,
        project: Any = _UNSET,
    ) -> dict[str, Any]:
        """Deko-style targeted text replacement with optimistic lock and atomic rollback."""
        safe_slug = validate_slug(slug)
        if not edits:
            raise ArtifactEditConflictError("edits must contain at least one replacement")

        with _slug_lock(self.artifacts_root, safe_slug):
            existing = self._read_manifest(safe_slug)
            if existing is None:
                raise ArtifactNotFoundError(f"artifact not found: {safe_slug}")
            current_ver = int(existing["current_version"])
            if int(base_version) != current_ver:
                raise ArtifactVersionConflictError(
                    current_version=current_ver,
                    message=f"version conflict: expected {current_ver}, got {base_version}",
                )

            target_rel = validate_rel_path(path) if path else validate_rel_path(existing["entry_file"])
            prev_versions = list(existing.get("versions") or [])
            prev_meta = next((v for v in prev_versions if int(v["version"]) == current_ver), prev_versions[-1])
            file_map = self._load_version_files_bytes(safe_slug, current_ver, list(prev_meta.get("files") or []))
            if target_rel not in file_map:
                raise ArtifactNotFoundError(f"file {target_rel!r} not found in version {current_ver}")

            try:
                working = file_map[target_rel].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ArtifactEditConflictError(f"file {target_rel!r} is not UTF-8 text") from exc

            for idx, item in enumerate(edits):
                old_text = item.get("old_text")
                new_text = item.get("new_text")
                if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
                    raise ArtifactEditConflictError(f"edit #{idx} requires non-empty string old_text and string new_text")
                occurrences = working.count(old_text)
                if occurrences == 0:
                    raise ArtifactEditConflictError(f"edit #{idx}: old_text not found in {target_rel}")
                if occurrences > 1:
                    raise ArtifactEditConflictError(
                        f"edit #{idx}: old_text matched {occurrences} times in {target_rel} (must match exactly once)"
                    )
                working = working.replace(old_text, new_text, 1)

            file_map[target_rel] = working.encode("utf-8")
            next_ver = current_ver + 1
            now = utc_now_iso()
            entries = self._write_version_files(safe_slug, next_ver, file_map)
            total_bytes = sum(e.size_bytes for e in entries)
            resolved_summary = self._resolve_summary(
                kind=existing["kind"],
                entry_file=existing["entry_file"],
                file_map=file_map,
                explicit_summary=None,
                fallback_summary=existing.get("summary"),
            )
            ver_summary = ArtifactVersionSummary(
                version=next_ver,
                label=label,
                entry_file=existing["entry_file"],
                file_count=len(entries),
                size_bytes=total_bytes,
                sha256=_version_digest(entries),
                created_at=now,
            )
            next_project = existing.get("project") if project is _UNSET else project
            manifest = {
                **existing,
                "title": title.strip() if isinstance(title, str) and title.strip() else existing["title"],
                "project": next_project,
                "summary": resolved_summary,
                "current_version": next_ver,
                "size_bytes": total_bytes,
                "file_count": len(entries),
                "updated_at": now,
                "versions": [*prev_versions, {**ver_summary.to_dict(), "files": [e.to_dict() for e in entries]}],
            }
            self._write_manifest(safe_slug, manifest)
            return self._index_manifest(manifest, file_map)

    def update_metadata(
        self,
        *,
        slug: str,
        title: Any = _UNSET,
        project: Any = _UNSET,
        summary: Any = _UNSET,
        icon: Any = _UNSET,
    ) -> dict[str, Any]:
        """Update artifact metadata without bumping ``current_version``."""
        safe_slug = validate_slug(slug)
        with _slug_lock(self.artifacts_root, safe_slug):
            manifest = self._read_manifest(safe_slug)
            now = utc_now_iso()
            if manifest is not None:
                if title is not _UNSET and isinstance(title, str) and title.strip():
                    manifest["title"] = title.strip()
                if project is not _UNSET:
                    manifest["project"] = project
                if summary is not _UNSET:
                    manifest["summary"] = summary
                if icon is not _UNSET:
                    manifest["icon"] = icon
                manifest["updated_at"] = now
                self._write_manifest(safe_slug, manifest)
                return self._index_manifest(manifest)

            detail = self.index.get_artifact(safe_slug)
            if detail is None:
                raise ArtifactNotFoundError(f"artifact not found: {safe_slug}")
            overrides = self.auto_overrides()
            entry_override = dict(overrides.get(safe_slug) or {})
            for field_name, value in (("title", title), ("project", project), ("summary", summary), ("icon", icon)):
                if value is not _UNSET:
                    if field_name == "title" and (not isinstance(value, str) or not value.strip()):
                        continue
                    detail[field_name] = value
                    entry_override[field_name] = value
            detail["updated_at"] = now
            overrides[safe_slug] = entry_override
            self._save_json_dict(_AUTO_OVERRIDES_NAME, overrides)

            summary_row = {k: v for k, v in detail.items() if k not in ("versions", "current_files")}
            versions_payload = [
                {**v, "files": detail["current_files"] if v["version"] == detail["current_version"] else []}
                for v in detail["versions"]
            ]
            self.index.upsert_artifact(summary_row, versions_payload)
            return detail

    def delete(self, slug: str) -> dict[str, Any]:
        """Delete an artifact's disk folder (if managed) and index records."""
        safe_slug = validate_slug(slug)
        with _slug_lock(self.artifacts_root, safe_slug):
            slug_dir = self._slug_dir(safe_slug)
            existed_disk = slug_dir.is_dir()
            detail = self.index.get_artifact(safe_slug)
            if not existed_disk and detail is None:
                raise ArtifactNotFoundError(f"artifact not found: {safe_slug}")
            if existed_disk:
                resolved_root = self.artifacts_root.resolve()
                resolved_dir = slug_dir.resolve()
                if resolved_root not in resolved_dir.parents:
                    raise ArtifactPathError("refusing to delete directory outside artifacts root")
                shutil.rmtree(resolved_dir)
            if detail is not None and detail.get("source") == "auto" and not existed_disk:
                tombstones = self._load_json_dict(_AUTO_TOMBSTONES_NAME)
                tombstones[safe_slug] = utc_now_iso()
                self._save_json_dict(_AUTO_TOMBSTONES_NAME, tombstones)
            self.index.delete_artifact(safe_slug)
            return {"deleted": True, "slug": safe_slug}

    def get_detail(self, slug: str) -> dict[str, Any]:
        """Return ``ArtifactDetail`` for *slug*, preferring disk manifest as source of truth."""
        safe_slug = validate_slug(slug)
        manifest = self._read_manifest(safe_slug)
        if manifest is not None:
            return self._manifest_to_detail(manifest)
        detail = self.index.get_artifact(safe_slug)
        if detail is None:
            raise ArtifactNotFoundError(f"artifact not found: {safe_slug}")
        return detail

    def list_versions(self, slug: str) -> dict[str, Any]:
        detail = self.get_detail(slug)
        return {
            "slug": detail["slug"],
            "current_version": detail["current_version"],
            "versions": detail["versions"],
        }

    def resolve_file(self, slug: str, version: int, file_path: str | None = None) -> tuple[Path, str, int, str, str]:
        """Resolve an artifact version file for streaming or reading.

        Returns ``(resolved_path, rel_path, size_bytes, mime_type, sha256)``.
        Raises ``ArtifactPathError`` (403) on traversal, symlink escape, or sensitive files.
        """
        safe_slug = validate_slug(slug)
        detail = self.get_detail(safe_slug)
        ver_num = int(version)
        if not any(int(v["version"]) == ver_num for v in detail["versions"]):
            raise ArtifactNotFoundError(f"version {ver_num} not found for {safe_slug}")

        rel = validate_rel_path(file_path) if file_path is not None else validate_rel_path(detail["entry_file"])
        vdir = self._version_dir(safe_slug, ver_num)
        if vdir.is_dir():
            resolved = _ensure_within(vdir, vdir / rel)
            if not resolved.is_file():
                raise ArtifactNotFoundError(f"file {rel!r} not found in {safe_slug} v{ver_num}")
            data_stat = resolved.stat()
            mime = guess_mime_type(rel)
            sha = self._file_sha_from_detail(detail, ver_num, rel) or sha256_bytes(resolved.read_bytes())
            return resolved, rel, data_stat.st_size, mime, sha

        # Track 1 external disk file artifact (source == "auto")
        if detail.get("source") == "auto" and detail.get("file_path"):
            expected_rel = validate_rel_path(detail["entry_file"])
            if rel != expected_rel:
                raise ArtifactPathError("external artifact only serves its registered entry file")
            raw_ext = Path(str(detail["file_path"]))
            if not raw_ext.is_absolute():
                raise ArtifactPathError("external artifact path must be absolute")
            try:
                resolved = raw_ext.resolve(strict=True)
            except FileNotFoundError as exc:
                raise ArtifactNotFoundError("external artifact file no longer exists on disk") from exc
            except OSError as exc:
                raise ArtifactPathError("external artifact path is inaccessible") from exc
            if _is_sensitive_external_path(raw_ext) or _is_sensitive_external_path(resolved):
                raise ArtifactPathError("access to sensitive file is not allowed")
            if not resolved.is_file():
                raise ArtifactNotFoundError("external artifact is not a regular file")
            st = resolved.stat()
            mime = guess_mime_type(resolved.name)
            sha = self._file_sha_from_detail(detail, ver_num, rel) or sha256_bytes(resolved.read_bytes())
            return resolved, rel, st.st_size, mime, sha

        raise ArtifactNotFoundError(f"no stored file for {safe_slug} v{ver_num}")

    def _file_sha_from_detail(self, detail: dict[str, Any], version: int, rel_path: str) -> str | None:
        if version == detail["current_version"]:
            for item in detail.get("current_files") or []:
                if item.get("path") == rel_path and item.get("sha256"):
                    return str(item["sha256"])
        manifest = self._read_manifest(detail["slug"])
        if manifest:
            for ver in manifest.get("versions") or []:
                if int(ver.get("version", -1)) == version:
                    for item in ver.get("files") or []:
                        if item.get("path") == rel_path and item.get("sha256"):
                            return str(item["sha256"])
        return None

    def read_content(self, slug: str, version: int, path: str | None = None) -> dict[str, Any]:
        """Return version file content as UTF-8 text or base64 according to MIME and bytes."""
        safe_slug = validate_slug(slug)
        detail = self.get_detail(safe_slug)
        if detail.get("kind") == "link" and detail.get("url") and not self._version_dir(safe_slug, version).is_dir():
            url_text = str(detail["url"])
            raw = url_text.encode("utf-8")
            return {
                "slug": safe_slug,
                "version": int(version),
                "path": detail["entry_file"],
                "mime_type": "text/plain",
                "size_bytes": len(raw),
                "encoding": "utf-8",
                "content": url_text,
                "sha256": sha256_bytes(raw),
            }

        resolved, rel, size_bytes, mime, sha = self.resolve_file(safe_slug, version, path)
        raw = resolved.read_bytes()
        if is_text_mime(mime):
            try:
                text = raw.decode("utf-8")
                return {
                    "slug": safe_slug,
                    "version": int(version),
                    "path": rel,
                    "mime_type": mime,
                    "size_bytes": size_bytes,
                    "encoding": "utf-8",
                    "content": text,
                    "sha256": sha,
                }
            except UnicodeDecodeError:
                pass
        return {
            "slug": safe_slug,
            "version": int(version),
            "path": rel,
            "mime_type": mime,
            "size_bytes": size_bytes,
            "encoding": "base64",
            "content": base64.b64encode(raw).decode("ascii"),
            "sha256": sha,
        }

    def list_artifacts(
        self,
        *,
        q: str | None = None,
        kinds: list[str] | None = None,
        source: str | None = None,
        project: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List and search artifacts from ``index.db``, auto-rebuilding if corrupt."""
        conn, recovered = self.index.open_or_recover()
        conn.close()
        if recovered:
            self.reindex(full=True)
        result = self.index.list_artifacts(
            q=q,
            kinds=kinds,
            source=source,
            project=project,
            session_id=session_id,
            limit=limit,
            offset=offset,
        )
        for item in result["items"]:
            if item.get("source") != "published":
                continue
            needs_path = not item.get("file_path")
            needs_summary = not (item.get("summary") or "").strip() and item.get("kind") in AUTO_SUMMARY_KINDS
            if not (needs_path or needs_summary):
                continue
            manifest = self._read_manifest(item["slug"])
            if manifest is None:
                continue
            hydrated = self._manifest_to_detail(manifest)
            if needs_path:
                item["file_path"] = hydrated.get("file_path")
            if needs_summary:
                item["summary"] = hydrated.get("summary")
        return result

    def reconcile_disk_manifests(self) -> int:
        """Scan ``<artifacts_root>/*/manifest.json`` and upsert every valid manifest into ``index.db``."""
        root = self.artifacts_root
        if not root.is_dir():
            return 0
        count = 0
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            manifest_path = child / _MANIFEST_NAME
            if not manifest_path.is_file():
                continue
            manifest = self._read_manifest(child.name)
            if manifest is None or not manifest.get("slug"):
                continue
            try:
                self._index_manifest(manifest)
                count += 1
            except (OSError, ValueError, ArtifactError):
                _log.warning("Skipping invalid artifact manifest in %s", child, exc_info=True)
        return count

    def reindex(self, *, full: bool = False) -> dict[str, int]:
        """Reconcile disk manifests and run Track 1 incremental/full ``state.db`` scan."""
        from .scanner import scan_state_db

        started = time.monotonic()
        if full:
            self.index.reset()
        disk_count = self.reconcile_disk_manifests()
        scan_stats = scan_state_db(self, full=full)
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "scanned_sessions": int(scan_stats["scanned_sessions"]),
            "indexed_artifacts": disk_count + int(scan_stats["indexed_artifacts"]),
            "duration_ms": duration_ms,
        }
