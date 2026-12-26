"""Export a previewed Markdown report to Markdown, Word and PDF.

Ported from upstream ``hermes-agent`` (``27ee5cc19df``). The Desktop file
preview's Export menu calls these two routes. Both run the bundled
microsoft-office skill's ``report_export.py`` in the profile's shared
``documents`` environment on the host that owns the file:

- ``GET /api/fs/export-report/preflight`` says which formats can be written
  here and why not, before anything is written. It never builds the
  environment: a missing one is reported as the reason Word and PDF are
  unavailable.
- ``POST /api/fs/export-report`` writes selected available formats into a
  ``<stem>-export`` folder beside the report, from the exact text the preview
  showed (the approved snapshot), and returns the helper's reopen check.

A file on an SSH workspace is refused: the helper runs on this host.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException

from agent.file_safety import get_write_denied_error, is_write_approval_required
from hermes_cli._subprocess_compat import windows_hide_flags
from hermes_cli.artifacts.models import ArtifactValidationError, validate_slug
from hermes_cli.web_deps import late
from hermes_cli.web_models import ReportExportBody
from hermes_cli.web_routers.files import (
    _FS_TEXT_WRITE_MAX_BYTES,
    _fs_download_path,
    _fs_owned_session,
    _fs_profile_home,
    _fs_regular_file,
    _hosted_fs_read_guard,
    _is_host_file,
    _is_local_sensitive_path,
    _is_sensitive_path,
    _refuse_sensitive_write,
    _remote_fs_backend,
)
from hermes_cli.web_server_files import _file_url_path

router = APIRouter()

_config_profile_scope = late("_config_profile_scope", "hermes_cli.web_server_profiles")

FORMATS = ("md", "docx", "pdf")
_HELPER = ("productivity", "microsoft-office", "scripts", "report_export.py")
_TIMEOUT_SECONDS = 300
#: Why a format cannot be written, for formats the helper itself cannot judge.
_DOCUMENTS_MISSING = "documents_env_missing"
_REMOTE_WORKSPACE = "remote_workspace"
_HELPER_MISSING = "helper_missing"
_ARTIFACT_VERSION_DIR_RE = re.compile(r"^v[1-9][0-9]*$")


def _profile_artifacts_roots(profile: Optional[str]) -> tuple[Path, Path]:
    """Return ``(raw_artifacts_root, resolved_artifacts_root)`` for *profile*."""
    from hermes_constants import get_hermes_home

    with _config_profile_scope(profile):
        raw_root = Path(get_hermes_home()) / "artifacts"
    return raw_root, raw_root.resolve(strict=False)


def _artifact_rel_parts_without_symlinks(
    path: Path, raw_root: Path, resolved_root: Path
) -> tuple[str, ...] | None:
    """Return parts below ``artifacts/`` only when no ``..`` or symlink escapes *resolved_root*."""
    anchor: Path | None = None
    rel: Path | None = None
    for candidate_root in (resolved_root, raw_root):
        try:
            rel = path.relative_to(candidate_root)
            anchor = candidate_root
            break
        except ValueError:
            continue
    if anchor is None or rel is None or ".." in rel.parts:
        return None
    current = anchor
    for part in rel.parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            break
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
    try:
        resolved_rel = path.resolve(strict=False).relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved_rel.parts


def _valid_artifact_slug(segment: str) -> bool:
    try:
        return validate_slug(segment) == segment
    except ArtifactValidationError:
        return False


def _artifact_version_location(source: Path, profile: Optional[str]) -> tuple[Path, str] | None:
    """Return ``(slug_dir, version_dir)`` if *source* lives under ``<HERMES_HOME>/artifacts/<slug>/versions/v<N>/``."""
    raw_root, resolved_root = _profile_artifacts_roots(profile)
    parts = _artifact_rel_parts_without_symlinks(source, raw_root, resolved_root)
    if parts is None or len(parts) < 4:
        return None
    slug, section, ver_dir = parts[0], parts[1], parts[2]
    if section != "versions" or not _valid_artifact_slug(slug) or not _ARTIFACT_VERSION_DIR_RE.fullmatch(ver_dir):
        return None
    if _is_sensitive_path(source) or _is_local_sensitive_path(source):
        return None
    return resolved_root / slug, ver_dir


def _is_artifact_version_path(raw_path: str | Path, profile: Optional[str]) -> bool:
    """True for a non-sensitive file under the profile's ``artifacts/<slug>/versions/v<N>/``."""
    if isinstance(raw_path, str):
        text = raw_path.strip()
        if not text or "\x00" in text:
            return False
        if text.lower().startswith("file:"):
            try:
                text = _file_url_path(text)
            except ValueError:
                return False
        candidate = Path(text)
    else:
        candidate = Path(raw_path)
    if not candidate.is_absolute():
        return False
    return _artifact_version_location(candidate, profile) is not None


def _is_artifact_export_target(target: Path, profile: Optional[str]) -> bool:
    """True for a non-sensitive export file under ``<HERMES_HOME>/artifacts/<slug>/exports/<folder>/...``."""
    raw_root, resolved_root = _profile_artifacts_roots(profile)
    parts = _artifact_rel_parts_without_symlinks(target, raw_root, resolved_root)
    if parts is None or len(parts) < 4:
        return False
    slug, section, export_dir = parts[0], parts[1], parts[2]
    if section != "exports" or not _valid_artifact_slug(slug) or not export_dir or export_dir in (".", ".."):
        return False
    if _is_sensitive_path(target) or _is_local_sensitive_path(target):
        return False
    return True


def _helper_script() -> Path:
    from hermes_cli._startup_fast import project_root_str
    from hermes_constants import get_bundled_skills_dir

    return get_bundled_skills_dir(Path(project_root_str()) / "skills").joinpath(*_HELPER)


def _documents_python() -> Optional[Path]:
    """The profile's documents interpreter if it is already built; never builds it."""
    from pm import environment_python

    return environment_python("documents")


def _formats(requested: list[str]) -> list[str]:
    bad = [f for f in requested if f not in FORMATS]
    if bad or not requested:
        raise HTTPException(status_code=400, detail=f"formats must be chosen from {list(FORMATS)}")
    return list(dict.fromkeys(requested))


def _helper_argv(python: Optional[Path], helper: Path, args: list[str]) -> list[str]:
    if python is not None:
        return [str(python), str(helper), *args]
    from tools.runtime_compat import is_frozen_runtime

    if is_frozen_runtime():
        return [sys.executable, "__run-script", str(helper), *args]
    return [sys.executable, str(helper), *args]


def _run_helper(python: Optional[Path], args: list[str]) -> dict:
    from terminal_backends.local import build_subprocess_env

    helper = _helper_script()
    if not helper.is_file():
        raise HTTPException(
            status_code=503,
            detail="report export helper script is not installed on this host",
        )
    proc = subprocess.run(
        _helper_argv(python, helper, args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_TIMEOUT_SECONDS,
        env=build_subprocess_env(strip_launch_profile=True, extra={"PYTHONIOENCODING": "utf-8"}),
        stdin=subprocess.DEVNULL,
        check=False,
        creationflags=windows_hide_flags(),
    )
    try:
        return json.loads(proc.stdout)
    except ValueError:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ["no output"]
        raise HTTPException(status_code=500, detail=f"report export helper failed: {detail[0]}")


def _preflight(formats: list[str]) -> dict:
    if not _helper_script().is_file():
        return {"ready": [], "unavailable_codes": {f: _HELPER_MISSING for f in formats}}
    python = _documents_python()
    if python is None:
        missing = {f: _DOCUMENTS_MISSING for f in formats if f != "md"}
        return {"ready": [f for f in formats if f not in missing], "unavailable_codes": missing}
    return _run_helper(python, ["--preflight", "--formats", ",".join(formats)])


def _availability(formats: list[str], preflight: dict) -> dict:
    codes = preflight.get("unavailable_codes") or {}
    return {f: {"available": f not in codes, **({"reason": codes[f]} if f in codes else {})} for f in formats}


def _folder_status(folder: Path) -> tuple[bool, bool, bool]:
    return folder.is_symlink(), folder.exists(), folder.is_dir()


def _write_snapshot_file(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


@router.get("/api/fs/export-report/preflight")
async def export_report_preflight(path: str, profile: Optional[str] = None, session_id: Optional[str] = None):
    formats = list(FORMATS)
    await _fs_owned_session(session_id, profile)
    if (
        not await asyncio.to_thread(_is_artifact_version_path, path, profile)
        and await asyncio.to_thread(_remote_fs_backend, path, profile) is not None
    ):
        return {"formats": {f: {"available": False, "reason": _REMOTE_WORKSPACE} for f in formats}}
    with _config_profile_scope(profile):
        preflight = await asyncio.to_thread(_preflight, formats)
    return {"formats": _availability(formats, preflight)}


async def _guard_host_write(
    target: Path,
    requested: str,
    session: Optional[dict],
    session_id: Optional[str],
    profile: Optional[str],
) -> None:
    """Enforce the spot editor's host write guards on *target* without altering ``fs_write_text``."""
    cwd = (session or {}).get("cwd") or "" if session_id is not None else os.getcwd()
    await asyncio.to_thread(_refuse_sensitive_write, target, requested, Path(cwd))
    with _config_profile_scope(profile):
        denied = get_write_denied_error(str(target)) or is_write_approval_required(str(target))
    if denied:
        raise HTTPException(status_code=403, detail="Access to sensitive files is not allowed")
    if not (
        await asyncio.to_thread(_is_host_file, str(target), profile)
        or await asyncio.to_thread(_is_artifact_export_target, target, profile)
    ):
        await asyncio.to_thread(_hosted_fs_read_guard, target)


async def _delivery_folder(
    source: Path,
    names: list[str],
    session: Optional[dict],
    session_id: Optional[str],
    profile: Optional[str],
) -> Path:
    """Check each final path. A retry never reuses a previous export's files."""
    artifact_loc = await asyncio.to_thread(_artifact_version_location, source, profile)
    if artifact_loc is not None:
        slug_dir, ver_dir = artifact_loc
        base_dir = slug_dir / "exports"
        exp_link, exp_exists, exp_is_dir = await asyncio.to_thread(_folder_status, base_dir)
        if exp_link or (exp_exists and not exp_is_dir):
            raise HTTPException(status_code=403, detail="Export destination is not a plain folder")
        folder_prefix = f"{source.stem}-{ver_dir}-export"
    else:
        base_dir = source.parent
        folder_prefix = f"{source.stem}-export"

    folder = base_dir / folder_prefix
    for name in names:
        target = folder / name
        await _guard_host_write(target, str(target), session, session_id, profile)
    is_link, exists, is_dir = await asyncio.to_thread(_folder_status, folder)
    if is_link or (exists and not is_dir):
        raise HTTPException(status_code=403, detail="Export destination is not a plain folder")
    if exists:
        folder = base_dir / f"{folder_prefix}-{uuid4().hex[:10]}"
        for name in names:
            target = folder / name
            await _guard_host_write(target, str(target), session, session_id, profile)
    return folder


@router.post("/api/fs/export-report")
async def export_report(payload: ReportExportBody, profile: Optional[str] = None):
    formats = _formats(payload.formats)
    if len(payload.content.encode("utf-8")) > _FS_TEXT_WRITE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Content too large")
    session = await _fs_owned_session(payload.session_id, profile)
    if (
        not await asyncio.to_thread(_is_artifact_version_path, payload.path, profile)
        and await asyncio.to_thread(_remote_fs_backend, payload.path, profile) is not None
    ):
        raise HTTPException(status_code=409, detail=_REMOTE_WORKSPACE)
    source = await _fs_download_path(
        payload.path, profile, payload.session_id, session=session, decode_fallback=False, own_sandbox_only=True,
    )
    cwd = (session or {}).get("cwd") or "" if payload.session_id is not None else os.getcwd()
    await asyncio.to_thread(_refuse_sensitive_write, source, payload.path, Path(cwd))
    with _config_profile_scope(profile):
        source_denied = get_write_denied_error(str(source)) or is_write_approval_required(str(source))
    if source_denied:
        raise HTTPException(status_code=403, detail="Access to sensitive files is not allowed")
    if not await asyncio.to_thread(source.parent.is_dir):
        raise HTTPException(status_code=400, detail="Parent directory does not exist")
    with _config_profile_scope(profile):
        if not await asyncio.to_thread(lambda: _helper_script().is_file()):
            raise HTTPException(
                status_code=503,
                detail="report export helper script is not installed on this host",
            )
        documents = await asyncio.to_thread(_documents_python)
        with tempfile.TemporaryDirectory(prefix=".hermes-export-") as staging:
            snapshot = Path(staging) / f"{source.stem}.md"
            await asyncio.to_thread(_write_snapshot_file, snapshot, payload.content)
            args = [str(snapshot), "--base-dir", str(source.parent), "--formats", ",".join(formats), "--fresh"]
            if documents is None:
                args.append("--without-documents")
            plan = await asyncio.to_thread(_run_helper, documents, [*args, "--plan"])
            if not plan.get("ok"):
                raise HTTPException(status_code=422, detail=plan.get("error") or "report cannot be exported")
            profile_home = _fs_profile_home(profile)
            for name in plan.get("reads") or []:
                image = source.parent / name
                if not (
                    await asyncio.to_thread(_is_host_file, str(image), profile)
                    or await asyncio.to_thread(_is_artifact_version_path, image, profile)
                ):
                    await asyncio.to_thread(_hosted_fs_read_guard, image)
                await asyncio.to_thread(_fs_regular_file, image, profile_home)
            out_dir = await _delivery_folder(source, plan["writes"], session, payload.session_id, profile)
            result = await asyncio.to_thread(_run_helper, documents, [*args, "--out-dir", str(out_dir)])
            if not result.get("ok"):
                raise HTTPException(status_code=422, detail=result.get("error") or "report cannot be exported")
    result.pop("source", None)
    return {**result, "formats": _availability(formats, result)}
