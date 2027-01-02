"""Flow state directory layout, atomic JSON persistence and workflow config merge.

State lives under ``<get_hermes_home()>/cache/browser-use/flows/<digest>/`` resolved at
call time (never a module-level home path). ``BH_AGENT_WORKSPACE`` and
``_workspace_dir`` semantics are untouched.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


def workflow_defaults() -> dict:
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    return copy.deepcopy(DEFAULT_CONFIG["browser"]["workflow"])


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def merge_workflow_cfg(raw: Any) -> dict:
    defaults = workflow_defaults()
    if not isinstance(raw, dict):
        return defaults
    merged = _deep_merge(defaults, raw)
    if merged.get("mode") not in ("classic", "visual"):
        merged["mode"] = "classic"
    if merged.get("history_window_mode") not in ("eviction_aligned", "rolling_window"):
        merged["history_window_mode"] = "eviction_aligned"
    return merged


def flow_dir_for(session_id: Optional[str] = None, task_id: Optional[str] = None,
                 session: Optional[str] = None, home: Optional[Any] = None,
                 create: bool = True) -> Path:
    raw_key = f"{session_id or ''}\0{task_id or 'default'}\0{session or ''}"
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:20]
    root = Path(home if home is not None else get_hermes_home())
    fd = root / "cache" / "browser-use" / "flows" / digest
    if create:
        for sub in (fd, fd / "batches", fd / "frames", fd / "logs"):
            sub.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                try:
                    os.chmod(sub, 0o700)
                except OSError:
                    logger.debug("flow dir chmod skipped", exc_info=True)
    return fd


def default_flow(key: Optional[dict] = None) -> dict:
    return {
        "key": dict(key or {}),
        "epoch": 0,
        "counters": {"batches_used": 0, "final_results": 0},
        "frozen": False,
        "freeze_reason": "",
        "save_requested": False,
        "last_url": "",
        "frame": None,
        "viewport": None,
        "handoff": None,
        "recovery": {"state": "none"},
        "required_cells": [],
        "pending_goals": {},
        "unobserved_text": {},
        "readback": {},
        "progress_state": {},
        "recent_pairs": [],
        "todo": "",
        "goal": "",
        "single_input": None,
        "last_code_hash": "",
        "last_receipt_status": "",
        "last_dialog_ids": [],
        "rearm_history": [],
        "metrics": {},
    }


def atomic_write_json(path: Any, data: Any, *, mode_private: bool = True) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{id(data) & 0xffffffff:x}.tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    if mode_private and os.name == "posix":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            logger.debug("flow json chmod skipped", exc_info=True)
    os.replace(tmp, p)


def read_json(path: Any, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.loads(f.read())
    except (OSError, ValueError):
        return default


def load_flow(flow_dir: Any) -> dict:
    fd = Path(flow_dir)
    raw = read_json(fd / "flow.json", None)
    base = default_flow()
    if isinstance(raw, dict):
        merged = _deep_merge(base, {k: v for k, v in raw.items() if k not in ("counters",)})
        for ck, cv in raw.get("counters", {}).items() if isinstance(raw.get("counters"), dict) else ():
            if ck not in ("metrics",):
                merged["counters"][ck] = cv
        return merged
    return base


def save_flow(flow_dir: Any, flow: dict) -> None:
    flow["epoch"] = int(flow.get("epoch") or 0) + 1
    atomic_write_json(Path(flow_dir) / "flow.json", flow)


def append_readbacks(flow_dir: Any, entries: list[dict]) -> list[dict]:
    path = Path(flow_dir) / "readbacks.json"
    existing = read_json(path, [])
    if not isinstance(existing, list):
        existing = []
    updated = existing + list(entries)
    atomic_write_json(path, updated)
    return updated
