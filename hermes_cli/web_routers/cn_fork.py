"""CN-fork-only dashboard REST routes (Hermes CN Desktop contract).

Upstream split ``hermes_cli/web_server.py`` into ``web_routers/*``; the fork routes
below never existed upstream, so they live in one router that ``web_server`` includes
right after the upstream routers (before the SPA catch-all):

* ``GET  /api/version``      — public package-version probe (desktop compat check)
* ``POST /api/upload``       — P-002 composer paste/drop attachment upload
* ``GET  /api/mcp-servers``  — P-005 MCP name/enabled summary (no secrets)
* ``GET  /api/v2/events`` + ``POST /api/v2/rpc`` — P-009 SSE+POST gateway transport
  (DEPRECATED: desktop shells >= 0.4 use the native ``/api/ws``)

Keep the response shapes stable — the Desktop app depends on them.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import mimetypes
import re
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

_log = logging.getLogger("hermes_cli.web_server")
router = APIRouter()


def _session_token() -> str:
    from hermes_cli import web_server

    return web_server._SESSION_TOKEN


# ---------------------------------------------------------------------------
# /api/version
# ---------------------------------------------------------------------------


@router.get("/api/version")
async def api_version() -> JSONResponse:
    """Return the running dashboard/backend package version.

    Public and auth-free (``dashboard_auth.public_paths``) so the desktop shell can
    verify compatibility before it has finished bootstrapping the session.
    """
    from hermes_cli import __version__

    return JSONResponse({"version": __version__, "name": "hermes-agent"})


# ---------------------------------------------------------------------------
# P-002: POST /api/upload
# ---------------------------------------------------------------------------

_UPLOAD_MAX_BYTES = 50 * 1024 * 1024
_UPLOAD_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_UPLOAD_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _safe_upload_filename(filename: str) -> str:
    """Return a local-only filename safe to place in Hermes's upload cache."""
    name = Path((filename or "attachment").replace("\\", "/")).name.strip().replace("\x00", "")
    name = _UPLOAD_UNSAFE_FILENAME_RE.sub("_", name).strip(" .")
    if not name:
        name = "attachment"
    return name[:180]


def _parse_content_disposition(value: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for index, part in enumerate(value.split(";")):
        part = part.strip()
        if not part:
            continue
        if index == 0 and "=" not in part:
            result["type"] = part.lower()
            continue
        key, _, raw = part.partition("=")
        key = key.strip().lower()
        raw = raw.strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1].replace('\\"', '"')
        if key:
            result[key] = raw
    return result


def _parse_multipart_form(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, dict]]:
    """Small multipart/form-data parser for dashboard uploads.

    FastAPI's UploadFile route requires python-multipart at import time; the
    dashboard keeps that dependency optional, so this parser handles the single
    upload form the UI sends.
    """
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type, re.IGNORECASE)
    if not match:
        raise ValueError("multipart boundary missing")
    boundary = (match.group(1) or match.group(2) or "").encode("utf-8")
    if not boundary:
        raise ValueError("multipart boundary missing")

    fields: dict[str, str] = {}
    files: dict[str, dict] = {}
    delimiter = b"--" + boundary

    for raw_part in body.split(delimiter):
        if not raw_part or raw_part == b"--" or raw_part == b"--\r\n":
            continue
        part = raw_part
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"--"):
            part = part[:-2].rstrip(b"\r\n")
        elif part.endswith(b"\r\n"):
            part = part[:-2]
        try:
            header_blob, payload = part.split(b"\r\n\r\n", 1)
        except ValueError:
            continue

        headers: dict[str, str] = {}
        for line in header_blob.decode("utf-8", "replace").split("\r\n"):
            key, sep, value = line.partition(":")
            if sep:
                headers[key.strip().lower()] = value.strip()

        disposition = _parse_content_disposition(headers.get("content-disposition", ""))
        name = disposition.get("name", "")
        if not name:
            continue

        filename = disposition.get("filename")
        if filename is None:
            fields[name] = payload.decode("utf-8", "replace")
            continue

        files[name] = {
            "filename": filename,
            "content_type": headers.get("content-type") or "application/octet-stream",
            "content": payload,
        }

    return fields, files


def _unique_upload_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem or "attachment"
    suffix = candidate.suffix
    for index in range(2, 1000):
        next_candidate = directory / f"{stem}-{index}{suffix}"
        if not next_candidate.exists():
            return next_candidate
    raise ValueError("too many files with the same name")


@router.post("/api/upload")
async def upload_attachment(request: Request, profile: str | None = None):
    """Store a browser-selected attachment for the local dashboard UI.

    Files are written under ``<profile_home>/uploads/<session_id>/`` and the absolute
    path is returned so the TUI gateway can attach images or reference files in a
    follow-up prompt.

    [CN-fork] P-002 / P-202 — honors explicit ``profile`` query/form selector as well
    as ``native_profile_scope`` (via ``resolve_upload_home``) so multi-profile uploads
    land inside the owning profile's home without recreating deleted profiles. Enforces
    ``native_http._own_profile`` on multipart ``profile`` fields under native-HTTP
    grants and rejects conflicting query vs form ``profile`` selectors.
    """
    from hermes_cli.staged_uploads import ensure_profile_subdir, resolve_upload_home

    length_raw = request.headers.get("content-length")
    try:
        if length_raw and int(length_raw) > _UPLOAD_MAX_BYTES:
            raise HTTPException(status_code=413, detail="File too large")
    except ValueError:
        pass

    body = await request.body()
    if len(body) > _UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="File too large")

    try:
        fields, files = _parse_multipart_form(request.headers.get("content-type", ""), body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    session_id = (fields.get("session_id") or "default").strip()
    if not _UPLOAD_SESSION_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")

    upload = files.get("file")
    if not upload:
        raise HTTPException(status_code=400, detail="Missing file")

    content = upload["content"]
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")

    form_profile = fields.get("profile")
    principal = getattr(request.state, "native_http_principal", None)
    if principal is not None and form_profile is not None:
        from hermes_cli.dashboard_auth.native_http import _own_profile

        principal_profile_id = (
            principal.get("profile_id")
            if isinstance(principal, dict)
            else getattr(principal, "profile_id", None)
        )
        try:
            _own_profile(form_profile, principal_profile_id, current=True)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None

    query_profile_clean = profile.strip() if isinstance(profile, str) and profile.strip() else None
    form_profile_clean = (
        form_profile.strip() if isinstance(form_profile, str) and form_profile.strip() else None
    )
    if (
        query_profile_clean is not None
        and form_profile_clean is not None
        and query_profile_clean != form_profile_clean
    ):
        raise HTTPException(status_code=400, detail="Conflicting profile selectors")

    effective_profile = (
        query_profile_clean if query_profile_clean is not None else form_profile_clean
    )
    profile_home = resolve_upload_home(effective_profile)
    uploads_root = ensure_profile_subdir(
        profile_home,
        "uploads",
        denied="Upload directory permission denied",
        failed="Could not create upload directory",
    )
    upload_dir = uploads_root / session_id
    upload_dir.mkdir(parents=True, exist_ok=True)

    filename = _safe_upload_filename(str(upload.get("filename") or "attachment"))
    target = _unique_upload_path(upload_dir, filename)
    target.write_bytes(content)

    content_type = str(upload.get("content_type") or "")
    if not content_type or content_type == "application/octet-stream":
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"

    return {
        "ok": True,
        "filename": target.name,
        "path": str(target),
        "size": len(content),
        "mime_type": content_type,
    }


# ---------------------------------------------------------------------------
# P-005: GET /api/mcp-servers
# ---------------------------------------------------------------------------


@router.get("/api/mcp-servers")
async def list_mcp_servers_summary():
    """List configured MCP servers from config.yaml (name + enabled only).

    P-005: downstream-only; the Desktop panel health-check grid uses it for the MCP
    cell. command / args / env stay server-side because they routinely embed secrets.
    """
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _parse_enabled_flag

    config = load_config()
    raw = config.get("mcp_servers") or {}
    if not isinstance(raw, dict):
        raw = {}

    servers = []
    enabled_count = 0
    for name, cfg in raw.items():
        if not isinstance(cfg, dict):
            continue
        is_enabled = _parse_enabled_flag(cfg.get("enabled", True), default=True)
        if is_enabled:
            enabled_count += 1
        servers.append({"name": str(name), "enabled": bool(is_enabled)})
    servers.sort(key=lambda s: s["name"].lower())

    return {
        "summary": {"total": len(servers), "enabled": enabled_count},
        "servers": servers,
    }


# ---------------------------------------------------------------------------
# P-009: SSE+POST transport for clients that can't open a WebSocket to the
# dashboard. Same dispatcher surface as /api/ws, split across a one-way SSE
# stream and one-shot POSTs.
#
#   GET  /api/v2/events — SSE stream; query token=<session token>, optional
#        client_id=<id>; first frame ``event: client_id``, then the JSON-RPC
#        frames /api/ws emits (gateway.ready first); ``: ping`` every 15s.
#   POST /api/v2/rpc    — JSON-RPC request; header X-Hermes-Client-Id; replies
#        inline, or {"result": {"accepted": true, "async": true}} when the
#        handler ran on the worker pool (real response arrives on the stream).
# ---------------------------------------------------------------------------


@router.get("/api/v2/events")
async def gateway_events(request: Request) -> Any:
    # DEPRECATED (P-009): desktop shells >= 0.4 use the native /api/ws WebSocket.
    # Kept ONLY for older shells (<= 0.3.x, no self-update, ride hot-updated runtimes).
    _log.info("P-009 SSE transport in use (deprecated; desktop >= 0.4 uses /api/ws)")
    # EventSource can't set Authorization, so the token is on the query string;
    # /api/v2/events is in PUBLIC_API_PATHS so the gate lets it reach this check.
    token = request.query_params.get("token", "")
    if not hmac.compare_digest(token.encode(), _session_token().encode()):
        return PlainTextResponse("Unauthorized", status_code=401)

    from tui_gateway import server as _gw_server
    from tui_gateway.sse import SSE_CLIENTS, SSETransport, new_client_id

    requested = (request.query_params.get("client_id") or "").strip()
    if requested and requested not in SSE_CLIENTS and len(requested) <= 64:
        client_id = requested
    else:
        client_id = new_client_id()

    transport = SSETransport(client_id, asyncio.get_running_loop())
    SSE_CLIENTS[client_id] = transport

    transport.write(
        {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "type": "gateway.ready",
                "payload": {"skin": _gw_server.resolve_skin()},
            },
        }
    )

    async def streamer():
        try:
            async for chunk in transport.stream():
                yield chunk
        finally:
            transport.close()
            SSE_CLIENTS.pop(client_id, None)
            # Detach this client from every session it watched. Upstream's fan-out
            # (de25545dce) keeps the other live viewers attached; only sessions left
            # with no live client fall back to stdio so later emits never hit a
            # closed queue.
            for _sid, sess in _gw_server._detach_transport_from_sessions(transport):
                if sess.get("transport") is transport:
                    sess["transport"] = _gw_server._stdio_transport

    return StreamingResponse(
        streamer(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.post("/api/v2/rpc")
async def gateway_rpc(request: Request) -> JSONResponse:
    # Auth: regular header path — the dashboard gate already 401'd missing tokens.
    from tui_gateway import server as _gw_server
    from tui_gateway.sse import SSE_CLIENTS

    client_id = request.headers.get("x-hermes-client-id", "").strip()
    if not client_id:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32004,
                "message": "missing X-Hermes-Client-Id header; open /api/v2/events first"}},
            status_code=400,
        )

    transport = SSE_CLIENTS.get(client_id)
    if transport is None:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32004, "message": "unknown client_id; reconnect /api/v2/events"}},
            status_code=410,
        )

    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
            status_code=400,
        )

    # Dispatch on a worker thread; a crash surfaces as a JSON-RPC error (P-007).
    try:
        resp = await asyncio.to_thread(_gw_server.dispatch, body, transport)
    except Exception as exc:
        _log.exception("dispatch crashed for client %s", client_id)
        return JSONResponse(
            {"jsonrpc": "2.0", "id": body.get("id") if isinstance(body, dict) else None,
             "error": {"code": -32000, "message": f"dispatch crashed: {type(exc).__name__}: {exc}"}},
            status_code=500,
        )

    if resp is None:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": body.get("id") if isinstance(body, dict) else None,
             "result": {"accepted": True, "async": True}}
        )
    return JSONResponse(resp)
