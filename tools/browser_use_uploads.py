"""Host-owned upload allowlist, work_id ledger and single-file-input memory (P3, opt-in).

Facts recorded here are owned by the host gate thread (never the child report):
``in_flight`` is written atomically BEFORE dispatch and settles to ``dispatched`` on
confirmed completion, or ``unknown`` on failure/timeout/crash/next read. ``unknown``
blocks re-upload for the same ``work_id`` until host reconcile with explicit work_id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from hermes_constants import get_hermes_home
from tools.browser_use_flow_io import atomic_write_json, load_flow, read_json, save_flow

logger = logging.getLogger(__name__)

UPLOAD_STATES = frozenset({"dispatched", "unknown", "in_flight"})
UNKNOWN_UPLOAD_MESSAGE = "Upload effect is unknown for this work item; inspect the page and do not re-upload blindly"
SINGLE_FILE_MESSAGE = "Single-file input already received files; upload one file or inspect before replacing"
UNREACHABLE_FS_MESSAGE = (
    "This browser does not share the host filesystem (remote/container CDP); "
    "upload via a local session or provide browser-visible files."
)


def allowed_upload_roots(workspace: Optional[str] = None, extra_roots: Optional[list] = None,
                         home: Any = None) -> list[Path]:
    home_p = Path(home if home is not None else get_hermes_home())
    candidates: list[Path] = []
    if workspace:
        candidates.append(Path(workspace))
    candidates.extend([
        home_p / "attachments",
        home_p / "cache" / "documents",
        home_p / "cache" / "images",
        home_p / "composer-pastes",
    ])
    for r in extra_roots or []:
        if isinstance(r, str) and r.strip():
            candidates.append(Path(r))

    roots, seen = [], set()
    for c in candidates:
        try:
            rc = c.resolve()
            if not rc.is_dir():
                continue
            key = os.path.normcase(str(rc))
        except (OSError, RuntimeError):
            continue
        if key not in seen:
            seen.add(key)
            roots.append(rc)
    return roots


def _norm_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within_root(resolved: Path, root: Path) -> bool:
    nc_p, nc_r = _norm_key(resolved), _norm_key(root)
    try:
        return os.path.commonpath([nc_p, nc_r]) == nc_r
    except ValueError:
        return False


def _path_refusal(code: str, msg: str) -> dict:
    from agent.redact import redact_sensitive_text
    return {"ok": False, "code": code, "error": redact_sensitive_text(msg, force=True)[:400]}


def resolve_approved_files(files: list, roots: list[Path], max_bytes: int) -> tuple[Optional[list[tuple[str, str]]], Optional[dict]]:
    """Resolve strictly and verify root containment, regular file type and size caps."""
    out = []
    for raw in files:
        try:
            resolved = Path(raw).resolve(strict=True)
            st = os.stat(str(resolved))
        except (OSError, RuntimeError, ValueError) as exc:
            return None, _path_refusal("unapproved_file", f"File cannot be resolved ({type(exc).__name__}); check path")
        if not resolved.is_file() or not stat.S_ISREG(st.st_mode):
            return None, _path_refusal("unapproved_file", "Upload target must be a regular file (not a directory or device)")
        if not roots or not any(_is_within_root(resolved, r) for r in roots):
            return None, _path_refusal("unapproved_file", "File is outside the allowed upload roots")
        if int(st.st_size) > int(max_bytes):
            return None, _path_refusal("upload_too_large", f"File exceeds upload size cap ({max_bytes} bytes)")
        out.append((_norm_key(resolved), str(resolved)))
    return out, None


class UploadLedgerManager:
    """Per-flow host upload ledger shared by gate worker threads (one per batch)."""

    def __init__(self, flow_dir: Any, task_id: Optional[str] = None, workspace: Optional[str] = None,
                 extra_roots: Optional[list] = None, max_bytes: int = 100 * 1024 * 1024,
                 browser_fs_mode: str = "host_local", session_id: Optional[str] = None,
                 session: Optional[str] = None):
        self.flow_dir = Path(flow_dir)
        self.task_id = task_id
        self.workspace = workspace
        self.extra_roots = list(extra_roots or [])
        self.max_bytes = max(1, int(max_bytes))
        self.browser_fs_mode = str(browser_fs_mode or "remote_or_unknown")
        self._lock = threading.RLock()
        self._inflight: dict[str, dict] = {}
        if not (self.flow_dir / "flow.json").exists():
            flow = load_flow(self.flow_dir)
            flow["key"] = {"session_id": session_id or "", "task_id": task_id or "default", "session": session or ""}
            save_flow(self.flow_dir, flow)

    def _mark_corrupt(self, reason: str) -> None:
        path = self.flow_dir / "uploads.json"
        if path.exists():
            backup = self.flow_dir / f"uploads.corrupt-{int(time.time())}.json"
            try:
                os.replace(path, backup)
            except OSError:
                logger.debug("corrupt uploads backup failed", exc_info=True)
        atomic_write_json(self.flow_dir / "uploads_needs_attention.json",
                          {"reason": reason, "at": time.time()})

    def _load_ledger(self, *, settle_inflight: bool = True, settle_all: bool = False) -> tuple[Optional[dict], Optional[dict]]:
        marker = self.flow_dir / "uploads_needs_attention.json"
        if marker.exists():
            return None, _path_refusal("upload_ledger_attention", "Upload ledger is marked needs_attention; run host /browser reconcile")
        path = self.flow_dir / "uploads.json"
        if not path.exists():
            return {}, None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            self._mark_corrupt("unreadable uploads.json")
            return None, _path_refusal("upload_ledger_attention", "Upload ledger unreadable; marked needs_attention for host reconcile")
        if not self._valid_ledger_shape(data):
            self._mark_corrupt("invalid uploads.json shape")
            return None, _path_refusal("upload_ledger_attention", "Upload ledger shape invalid; marked needs_attention for host reconcile")
        changed = False
        if settle_inflight:
            active_nks = {nk for e in self._inflight.values() for nk in (e.get("norm_keys") or [])}
            for mapping in data.values():
                for k in list(mapping):
                    if mapping[k] == "in_flight" and (settle_all or k not in active_nks):
                        mapping[k] = "unknown"
                        changed = True
            if changed:
                try:
                    atomic_write_json(path, data)
                except OSError:
                    return None, _path_refusal("upload_ledger_write_failed", "Could not persist upload ledger settlement")
        return data, None

    @staticmethod
    def _valid_ledger_shape(data: Any) -> bool:
        if not isinstance(data, dict):
            return False
        for _wid, mapping in data.items():
            if not isinstance(mapping, dict):
                return False
            for _p, state in mapping.items():
                if not isinstance(state, str) or state not in UPLOAD_STATES:
                    return False
        return True

    def settle(self) -> dict:
        with self._lock:
            data, err = self._load_ledger(settle_inflight=True)
            if err:
                return err
            return {"ok": True, "ledger": data}

    def settle_all(self) -> None:
        """Host batch-end settlement under manager lock: every leftover in_flight -> unknown."""
        with self._lock:
            self._inflight.clear()
            _data, _err = self._load_ledger(settle_inflight=True, settle_all=True)

    def _target_info(self, args: dict) -> tuple[list, str, Optional[str]]:
        flow = load_flow(self.flow_dir)
        frame = flow.get("frame") or {}
        url = flow.get("last_url") or frame.get("url") or ""
        parts = urlsplit(url)
        url_key = f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.scheme else url
        model_size = frame.get("model_size") or [0, 0]
        try:
            xs, ys = round(float(args.get("x_css") or 0)), round(float(args.get("y_css") or 0))
        except (TypeError, ValueError):
            xs, ys = 0, 0
        sig = [str(args.get("target_id") or ""), url_key, xs, ys,
               model_size[0] if len(model_size) > 0 else 0,
               model_size[1] if len(model_size) > 1 else 0]
        pix = frame.get("pixel_sha256")
        return sig, str(pix or ""), url_key

    def _single_input_blocked(self, sig: list, pixel_sha: str, url_key: str, count: int) -> bool:
        ug_path = self.flow_dir / "upload_guard.json"
        ug = read_json(ug_path, {}) or {}
        if not isinstance(ug, dict):
            ug = {}
        stored = ug.get("single_input")
        if isinstance(stored, dict) and (stored.get("pixel_sha256") != pixel_sha or stored.get("url_key") != url_key):
            ug["single_input"] = None
            stored = None
            try:
                atomic_write_json(ug_path, ug)
            except OSError:
                logger.debug("single_input invalidation write failed", exc_info=True)
        return bool(count > 1 and isinstance(stored, dict) and stored.get("sig") == sig)

    def verdict(self, args: dict) -> dict:
        mode = args.get("mode", "input")
        work_id = args.get("work_id")
        files = args.get("files")
        if not isinstance(work_id, str) or not work_id.strip() or len(work_id) > 160:
            return _path_refusal("invalid_work_id", "work_id must be a non-blank string of 1..160 characters")
        if not isinstance(files, list) or not (1 <= len(files) <= 20) or not all(isinstance(f, str) and f.strip() for f in files):
            return _path_refusal("invalid_args", "files must be 1..20 non-empty path strings")
        if mode != "input":
            return _path_refusal("unsupported_upload_mode", "Only mode='input' is supported when upload_ledger is enabled")
        if self.browser_fs_mode != "host_local":
            return _path_refusal("upload_filesystem_unreachable", UNREACHABLE_FS_MESSAGE)

        roots = allowed_upload_roots(self.workspace, self.extra_roots)
        resolved_items, r_err = resolve_approved_files(files, roots, self.max_bytes)
        if r_err is not None or resolved_items is None:
            return r_err or _path_refusal("unapproved_file", "File validation failed")

        sig, pixel_sha, url_key = self._target_info(args)
        with self._lock:
            data, l_err = self._load_ledger(settle_inflight=True)
            if l_err is not None or data is None:
                return l_err or _path_refusal("upload_ledger_attention", "Ledger unavailable")

            mapping = data.get(work_id) or {}
            for nk, _real in resolved_items:
                if mapping.get(nk) in ("unknown", "in_flight"):
                    return _path_refusal("upload_effect_unknown", UNKNOWN_UPLOAD_MESSAGE)

            # Plan order §4.9(c): dedup skip (step 4) runs BEFORE single_file_input precheck (step 5).
            remaining = [(nk, real) for nk, real in resolved_items if mapping.get(nk) != "dispatched"]
            if not remaining:
                return {"ok": True, "already_dispatched": True, "files_to_upload": [], "upload_id": None}
            if self._single_input_blocked(sig, pixel_sha, url_key, len(remaining)):
                return _path_refusal("single_file_input", SINGLE_FILE_MESSAGE)

            target_map = data.setdefault(work_id, {})
            for nk, _real in remaining:
                target_map[nk] = "in_flight"
            try:
                atomic_write_json(self.flow_dir / "uploads.json", data)
            except OSError:
                return _path_refusal("upload_ledger_write_failed", "Could not persist in_flight upload ledger; refusing dispatch")

            upload_id = hashlib.sha256(secrets.token_bytes(16)).hexdigest()[:16]
            self._inflight[upload_id] = {
                "work_id": work_id, "norm_keys": [nk for nk, _ in remaining],
                "count": len(remaining), "sig": sig, "pixel_sha256": pixel_sha, "url_key": url_key,
            }
            return {
                "ok": True, "upload_id": upload_id,
                "files_to_upload": [real for _nk, real in remaining], "already_dispatched": False,
            }

    def done(self, args: dict) -> dict:
        upload_id = args.get("upload_id")
        ok = args.get("ok")
        if not isinstance(upload_id, str) or type(ok) is not bool:
            return _path_refusal("invalid_args", "upload_done requires upload_id string and boolean ok")
        with self._lock:
            data, l_err = self._load_ledger(settle_inflight=False)
            if l_err is not None or data is None:
                return l_err or _path_refusal("upload_ledger_attention", "Ledger unavailable")
            entry = self._inflight.pop(upload_id, None)
            if entry is None:
                return {"ok": False, "code": "unknown_upload_id", "error": "Unknown or already completed upload_id"}
            mapping = data.setdefault(entry["work_id"], {})
            for nk in entry["norm_keys"]:
                mapping[nk] = "dispatched" if ok else "unknown"
            try:
                atomic_write_json(self.flow_dir / "uploads.json", data)
            except OSError:
                return _path_refusal("upload_ledger_write_failed", "Could not persist upload completion state")

            if ok and int(entry.get("count") or 0) > 1 and args.get("multiple") is False:
                ug = read_json(self.flow_dir / "upload_guard.json", {}) or {}
                if not isinstance(ug, dict):
                    ug = {}
                ug["single_input"] = {
                    "sig": entry["sig"], "pixel_sha256": entry["pixel_sha256"],
                    "url_key": entry["url_key"], "pixel_baseline_pending": True, "at": time.time(),
                }
                try:
                    atomic_write_json(self.flow_dir / "upload_guard.json", ug)
                except OSError:
                    logger.debug("single_input memory write failed", exc_info=True)
            return {"ok": True, "state": ("dispatched" if ok else "unknown"), "count": len(entry["norm_keys"])}


def invalidate_single_input_on_clicks(flow_dir: Any, report: dict) -> None:
    """Clear single_input memory when a different control was clicked (§4.9(c)4 clear rules)."""
    ug_path = Path(flow_dir) / "upload_guard.json"
    if not ug_path.exists():
        return
    ug = read_json(ug_path, None)
    if not isinstance(ug, dict) or not isinstance(ug.get("single_input"), dict):
        return
    stored = ug["single_input"]
    sig = stored.get("sig") if isinstance(stored.get("sig"), list) else []
    if len(sig) < 4:
        return
    sx, sy = sig[2], sig[3]
    for rec in report.get("dispatch_records") or []:
        if not isinstance(rec, dict) or rec.get("op") not in ("click", "clear_and_type") or rec.get("ok") is False:
            continue
        p = rec.get("params") or {}
        try:
            x, y = round(float(p["x_css"])), round(float(p["y_css"]))
        except (KeyError, TypeError, ValueError):
            continue
        if abs(x - sx) > 5 or abs(y - sy) > 5:
            ug["single_input"] = None
            atomic_write_json(ug_path, ug)
            return
