"""Artifact library REST routes (``/api/artifacts``) and gateway WS event broadcasts.

Implements the frozen Artifact MVP Core contract:
  - ``GET    /api/artifacts``
  - ``POST   /api/artifacts``
  - ``POST   /api/artifacts/reindex``
  - ``GET    /api/artifacts/{slug}``
  - ``PATCH  /api/artifacts/{slug}``
  - ``DELETE /api/artifacts/{slug}``
  - ``PATCH  /api/artifacts/{slug}/edit``
  - ``GET    /api/artifacts/{slug}/versions``
  - ``GET    /api/artifacts/{slug}/versions/{version}/content``
  - ``GET    /api/artifacts/{slug}/versions/{version}/files/{file_path:path}``
"""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from hermes_cli.artifacts import (
    ArtifactEditConflictError,
    ArtifactNotFoundError,
    ArtifactPathError,
    ArtifactStore,
    ArtifactValidationError,
    ArtifactVersionConflictError,
    content_type_header,
)
from hermes_cli.web_deps import late
from hermes_cli.web_models import (
    ArtifactEditBody,
    ArtifactMetadataPatchBody,
    ArtifactPublishBody,
    ArtifactReindexBody,
)

_log = logging.getLogger("hermes_cli.web_server")
router = APIRouter()

_config_profile_scope = late("_config_profile_scope", "hermes_cli.web_server_profiles")

ARTIFACT_EVENTS: tuple[str, ...] = ("artifact.created", "artifact.updated", "artifact.deleted")
_STREAM_CHUNK_BYTES = 64 * 1024


def _artifact_event_payload(detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "slug": detail["slug"],
        "title": detail["title"],
        "kind": detail["kind"],
        "source": detail["source"],
        "current_version": int(detail["current_version"]),
        "session_id": detail.get("session_id"),
        "updated_at": detail["updated_at"],
    }


def _emit_artifact_event(event_name: str, payload: dict[str, Any]) -> None:
    """Broadcast an artifact lifecycle event over the gateway WS bus, silently degrading if inactive."""
    try:
        from tui_gateway.server import _broadcast_global_event
    except ImportError:
        return
    try:
        _broadcast_global_event(event_name, payload)
    except (RuntimeError, ValueError, TypeError, OSError):
        _log.debug("artifact WS broadcast skipped for %s", event_name, exc_info=True)


def _store_for_profile(profile: Optional[str]) -> ArtifactStore:
    from hermes_constants import get_hermes_home

    with _config_profile_scope(profile):
        home = Path(get_hermes_home())
    return ArtifactStore(hermes_home=home)


def _error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ArtifactVersionConflictError):
        return JSONResponse(
            status_code=409,
            content={"error": "version_conflict", "current_version": exc.current_version},
        )
    if isinstance(exc, ArtifactEditConflictError):
        return JSONResponse(status_code=422, content={"error": "edit_conflict", "detail": str(exc)})
    if isinstance(exc, ArtifactPathError):
        return JSONResponse(status_code=403, content={"detail": str(exc)})
    if isinstance(exc, ArtifactNotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(exc)})
    if isinstance(exc, ArtifactValidationError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    raise exc


def _raw_request_has_traversal(request: Request, file_path: str) -> bool:
    """Detect encoded/unencoded path traversal before Starlette normalizes segments."""
    raw_bytes = request.scope.get("raw_path")
    candidates = [file_path]
    if isinstance(raw_bytes, (bytes, bytearray)):
        raw_text = raw_bytes.decode("latin-1", errors="replace")
        candidates.append(raw_text)
        candidates.append(urllib.parse.unquote(raw_text))
    candidates.append(urllib.parse.unquote(file_path))
    for cand in candidates:
        if "\x00" in cand or "\\" in cand:
            return True
        if "/../" in cand or cand.endswith("/..") or cand.startswith("../") or cand == "..":
            return True
    return False


def _parse_byte_range(range_header: str, size: int) -> tuple[int, int, bool]:
    """Parse one RFC 7233 byte range as ``(start, length, partial)``."""
    if not range_header:
        return 0, size, False
    unit, sep, value = range_header.partition("=")
    value = value.strip()
    if unit.strip().lower() != "bytes" or not sep or not value or "," in value:
        raise HTTPException(
            status_code=416,
            detail="Invalid range",
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    start_s, dash, end_s = value.partition("-")
    if (
        not dash
        or (start_s and (not start_s.isascii() or not start_s.isdecimal()))
        or (end_s and (not end_s.isascii() or not end_s.isdecimal()))
        or len(start_s) > 20
        or len(end_s) > 20
    ):
        raise HTTPException(
            status_code=416,
            detail="Invalid range",
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    if not start_s:
        suffix_len = int(end_s or "0")
        if suffix_len <= 0 or size <= 0:
            raise HTTPException(
                status_code=416,
                detail="Range not satisfiable",
                headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
            )
        length = min(suffix_len, size)
        return size - length, length, True
    start = int(start_s)
    if start >= size:
        raise HTTPException(
            status_code=416,
            detail="Range not satisfiable",
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    end = size - 1 if not end_s else min(int(end_s), size - 1)
    if end < start:
        raise HTTPException(
            status_code=416,
            detail="Range not satisfiable",
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    return start, end - start + 1, True


def _iter_file_slice(handle: BinaryIO, start: int, length: int) -> Iterator[bytes]:
    try:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(_STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        handle.close()


class _ClosingStreamingResponse(StreamingResponse):
    """Ensure the bound file descriptor closes even on early client disconnect."""

    def __init__(self, *args: Any, close_handle: BinaryIO, **kwargs: Any) -> None:
        self._close_handle = close_handle
        super().__init__(*args, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._close_handle.close()


@router.get("/api/artifacts")
async def list_artifacts(
    q: Optional[str] = None,
    kind: Optional[str] = None,
    source: Optional[str] = None,
    project: Optional[str] = None,
    session_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    profile: Optional[str] = None,
):
    kinds = [part.strip().lower() for part in kind.split(",") if part.strip()] if kind else None

    def _run() -> dict[str, Any]:
        store = _store_for_profile(profile)
        return store.list_artifacts(
            q=q,
            kinds=kinds,
            source=source,
            project=project,
            session_id=session_id,
            limit=limit,
            offset=offset,
        )

    return await asyncio.to_thread(_run)


@router.post("/api/artifacts/reindex")
async def reindex_artifacts(
    payload: Optional[ArtifactReindexBody] = Body(default=None),
    profile: Optional[str] = None,
):
    full = bool(payload.full) if payload is not None else False

    def _run() -> dict[str, int]:
        store = _store_for_profile(profile)
        return store.reindex(full=full)

    return await asyncio.to_thread(_run)


@router.post("/api/artifacts")
async def publish_artifact(payload: ArtifactPublishBody, profile: Optional[str] = None):
    files_arg = (
        [
            {
                "as": item.as_ if item.as_ is not None else item.path,
                "content": item.content,
                "content_base64": item.content_base64,
            }
            for item in payload.files
        ]
        if payload.files is not None
        else None
    )

    def _run() -> tuple[dict[str, Any], bool, bool]:
        store = _store_for_profile(profile)
        had_dedup = (
            payload.source == "auto"
            and bool(payload.session_id)
            and bool(payload.content_hash)
            and store.index.find_auto_dedup(payload.session_id or "", payload.content_hash or "") is not None
        )
        detail, created = store.publish(
            title=payload.title,
            kind=payload.kind,
            source=payload.source,
            slug=payload.slug,
            base_version=payload.base_version,
            icon=payload.icon,
            summary=payload.summary,
            project=payload.project,
            session_id=payload.session_id,
            session_title=payload.session_title,
            label=payload.label,
            entry_file=payload.entry_file,
            content=payload.content,
            content_base64=payload.content_base64,
            files=files_arg,
            mode=payload.mode,
            remove=payload.remove,
            language=payload.language,
            url=payload.url,
            file_path=payload.file_path,
            content_hash=payload.content_hash,
        )
        return detail, created, had_dedup

    try:
        detail, created, had_dedup = await asyncio.to_thread(_run)
    except (
        ArtifactVersionConflictError,
        ArtifactEditConflictError,
        ArtifactPathError,
        ArtifactNotFoundError,
        ArtifactValidationError,
    ) as exc:
        return _error_response(exc)

    if created:
        _emit_artifact_event("artifact.created", _artifact_event_payload(detail))
    elif not had_dedup:
        _emit_artifact_event("artifact.updated", _artifact_event_payload(detail))
    return JSONResponse(status_code=201 if created else 200, content=detail)


@router.get("/api/artifacts/{slug}")
async def get_artifact(slug: str, profile: Optional[str] = None):
    def _run() -> dict[str, Any]:
        return _store_for_profile(profile).get_detail(slug)

    try:
        return await asyncio.to_thread(_run)
    except (ArtifactNotFoundError, ArtifactValidationError, ArtifactPathError) as exc:
        return _error_response(exc)


@router.get("/api/artifacts/{slug}/versions")
async def list_artifact_versions(slug: str, profile: Optional[str] = None):
    def _run() -> dict[str, Any]:
        return _store_for_profile(profile).list_versions(slug)

    try:
        return await asyncio.to_thread(_run)
    except (ArtifactNotFoundError, ArtifactValidationError, ArtifactPathError) as exc:
        return _error_response(exc)


@router.get("/api/artifacts/{slug}/versions/{version}/content")
async def get_artifact_version_content(
    slug: str,
    version: int,
    path: Optional[str] = None,
    profile: Optional[str] = None,
):
    def _run() -> dict[str, Any]:
        return _store_for_profile(profile).read_content(slug, version, path)

    try:
        return await asyncio.to_thread(_run)
    except (ArtifactNotFoundError, ArtifactValidationError, ArtifactPathError) as exc:
        return _error_response(exc)


@router.get("/api/artifacts/{slug}/versions/{version}/files/{file_path:path}")
async def stream_artifact_version_file(
    slug: str,
    version: int,
    file_path: str,
    request: Request,
    profile: Optional[str] = None,
):
    if _raw_request_has_traversal(request, file_path):
        return JSONResponse(status_code=403, content={"detail": "path traversal is not allowed"})

    def _open_resolved() -> tuple[BinaryIO, int, str, str]:
        store = _store_for_profile(profile)
        resolved, _rel, size_bytes, mime, sha = store.resolve_file(slug, version, file_path)
        handle = resolved.open("rb")
        return handle, size_bytes, mime, sha

    try:
        handle, size_bytes, mime, sha = await asyncio.to_thread(_open_resolved)
    except (ArtifactNotFoundError, ArtifactValidationError, ArtifactPathError) as exc:
        return _error_response(exc)
    except OSError:
        return JSONResponse(status_code=404, content={"detail": "file not readable"})

    try:
        start, length, partial = _parse_byte_range(request.headers.get("range", ""), size_bytes)
        end = start + length - 1
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "Content-Length": str(length),
            "ETag": f'"{sha}"',
            "X-Content-Type-Options": "nosniff",
        }
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end}/{size_bytes}"
        return _ClosingStreamingResponse(
            _iter_file_slice(handle, start, length),
            close_handle=handle,
            status_code=206 if partial else 200,
            media_type=content_type_header(mime),
            headers=headers,
        )
    except BaseException:
        handle.close()
        raise


@router.patch("/api/artifacts/{slug}/edit")
async def edit_artifact_version(slug: str, payload: ArtifactEditBody, profile: Optional[str] = None):
    fields_set = payload.model_fields_set
    edits_list = [{"old_text": item.old_text, "new_text": item.new_text} for item in payload.edits]

    def _run() -> dict[str, Any]:
        store = _store_for_profile(profile)
        kwargs: dict[str, Any] = {
            "slug": slug,
            "base_version": payload.base_version,
            "edits": edits_list,
            "path": payload.path,
            "title": payload.title,
            "label": payload.label,
        }
        if "project" in fields_set:
            kwargs["project"] = payload.project
        return store.edit_version(**kwargs)

    try:
        detail = await asyncio.to_thread(_run)
    except (
        ArtifactVersionConflictError,
        ArtifactEditConflictError,
        ArtifactPathError,
        ArtifactNotFoundError,
        ArtifactValidationError,
    ) as exc:
        return _error_response(exc)

    _emit_artifact_event("artifact.updated", _artifact_event_payload(detail))
    return detail


@router.patch("/api/artifacts/{slug}")
async def patch_artifact_metadata(slug: str, payload: ArtifactMetadataPatchBody, profile: Optional[str] = None):
    fields_set = payload.model_fields_set

    def _run() -> dict[str, Any]:
        store = _store_for_profile(profile)
        kwargs: dict[str, Any] = {"slug": slug}
        for name in ("title", "project", "summary", "icon"):
            if name in fields_set:
                kwargs[name] = getattr(payload, name)
        return store.update_metadata(**kwargs)

    try:
        detail = await asyncio.to_thread(_run)
    except (ArtifactNotFoundError, ArtifactValidationError, ArtifactPathError) as exc:
        return _error_response(exc)

    _emit_artifact_event("artifact.updated", _artifact_event_payload(detail))
    return detail


@router.delete("/api/artifacts/{slug}")
async def delete_artifact(slug: str, profile: Optional[str] = None):
    def _run() -> tuple[dict[str, Any], dict[str, Any]]:
        store = _store_for_profile(profile)
        detail = store.get_detail(slug)
        deleted = store.delete(slug)
        return detail, deleted

    try:
        detail, deleted = await asyncio.to_thread(_run)
    except (ArtifactNotFoundError, ArtifactValidationError, ArtifactPathError) as exc:
        return _error_response(exc)

    _emit_artifact_event("artifact.deleted", _artifact_event_payload(detail))
    return deleted
