"""Semantic before/after AX diff and bounded session frame caches for ``computer_use``.

Pure diff helpers produce compact, deterministic model-facing lines keyed by capture element refs
(``e1``..``eN``):

    ~ e1: label "Old Title" -> "New Title"
    + e98 entry "User ID" [actions=['activate']]
    - e42 button "Loading..."
    ... (N more changes truncated)

Per-session state lives in two bounded LRU caches:
* ``_LAST_AX_MAP`` — latest ``{ref: signature}`` map keyed by ``(scoped_session_id, pid, window_id)``.
* ``_LAST_FULL_FRAME`` — latest full-resolution capture keyed by ``scoped_session_id`` for ``action="zoom"``.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Optional

from hermes_constants import get_hermes_home_override, hermes_home_key

logger = logging.getLogger(__name__)

_REF_DIGITS_RE = re.compile(r"(\d+)")
_STATE_KEYS = ("value", "checked", "disabled", "expanded", "selected", "actions")

_AX_MAP_LOCK = threading.Lock()
_LAST_AX_MAP: OrderedDict[tuple[Any, ...], dict[str, str]] = OrderedDict()
_LAST_AX_MAP_MAX = 32
_LAST_FULL_FRAME: OrderedDict[str, dict[str, Any]] = OrderedDict()
_LAST_FULL_FRAME_MAX = 16

DIFF_SKIP_ACTIONS = frozenset({
    "capture",
    "zoom",
    "wait",
    "list_apps",
    "list_windows",
    "focus_app",
    "batch",
})


def _field(element: Any, name: str, default: Any = "") -> Any:
    if isinstance(element, Mapping):
        return element.get(name, default)
    return getattr(element, name, default)


def ref_of(element: Any) -> str:
    """Stable short ref of a capture element (``e<index>``), else a deterministic fallback."""
    index = _field(element, "index", None)
    if isinstance(index, int) and not isinstance(index, bool):
        return f"e{index}"
    return str(_field(element, "ref", "") or _field(element, "element_id", "") or "").strip()


def _state_bits(element: Any) -> list[str]:
    attrs = _field(element, "attributes", None)
    bits: list[str] = []
    if isinstance(attrs, Mapping):
        for key in _STATE_KEYS:
            value = attrs.get(key)
            if value in (None, "", False):
                continue
            if key == "actions" and isinstance(value, (list, tuple)):
                bits.append("actions=" + str(list(value)))
            elif key in ("checked", "disabled", "expanded", "selected") and value is True:
                bits.append(key)
            else:
                bits.append(f"{key}={value}")
    actions = _field(element, "actions", None)
    if isinstance(actions, (list, tuple)) and actions and not any(b.startswith("actions=") for b in bits):
        bits.append("actions=" + str(list(actions)))
    return bits


def signature(element: Any) -> str:
    """Stable one-line signature of an element: role + quoted name + state annotations."""
    role = str(_field(element, "role", "") or "").strip()
    name = str(_field(element, "label", "") or _field(element, "name", "") or "").strip()
    name = " ".join(name.split())[:120]
    text = f'{role} "{name}"' if name else role
    bits = _state_bits(element)
    if bits:
        text = text + " " + " ".join(f"[{bit}]" for bit in bits)
    return text


def map_from_elements(elements: Iterable[Any] | None) -> dict[str, str]:
    """``{ref: signature}`` for a capture's element list (first element per ref wins)."""
    out: dict[str, str] = {}
    for element in elements or ():
        ref = ref_of(element)
        if ref:
            out.setdefault(ref, signature(element))
    return out


def _ref_sort_key(ref: str) -> tuple[tuple[int, Any], ...]:
    parts = _REF_DIGITS_RE.split(str(ref))
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p != "")


def _render_change(old: str, new: str) -> str:
    old_role, *old_rest = old.split(" ", 1)
    new_role, *new_rest = new.split(" ", 1)
    if old_role == new_role and old_rest and new_rest:
        return f"{old} -> {new_rest[0]}"
    return f"{old} -> {new}"


def diff(prev: Mapping[str, str], cur: Mapping[str, str], *, max_lines: int = 50) -> str:
    """Compact semantic diff between two ``{ref: signature}`` maps ("" when identical/empty)."""
    prev = prev or {}
    cur = cur or {}
    try:
        limit = max(1, int(max_lines))
    except (TypeError, ValueError):
        limit = 50
    changed = [
        f"~ {ref}: {_render_change(prev[ref], cur[ref])}"
        for ref in sorted(set(prev) & set(cur), key=_ref_sort_key)
        if prev[ref] != cur[ref]
    ]
    added = [f"+ {ref} {cur[ref]}" for ref in sorted(set(cur) - set(prev), key=_ref_sort_key)]
    removed = [f"- {ref} {prev[ref]}" for ref in sorted(set(prev) - set(cur), key=_ref_sort_key)]
    lines = changed + added + removed
    if not lines:
        return ""
    if len(lines) > limit:
        omitted = len(lines) - limit
        lines = lines[:limit] + [f"... ({omitted} more changes truncated)"]
    return "\n".join(lines)


def cu_config_value(key: str, default: Any) -> Any:
    """Read one key under ``computer_use`` from the active profile's config, falling back to ``default``."""
    try:
        from hermes_cli.config import load_config  # health: allow PLC0415 -- keep computer_use importable without fcntl

        cfg = (load_config() or {}).get("computer_use") or {}
    except Exception:  # health: allow BLE001 -- unreadable config falls back to safe default
        return default
    if isinstance(cfg, dict) and cfg.get(key) is not None:
        return cfg[key]
    return default


def semantic_diff_enabled() -> bool:
    from utils.env import is_truthy_value  # health: allow PLC0415 -- avoid importing utils/files.py (fcntl) at module load

    return is_truthy_value(cu_config_value("semantic_diff", True), default=True)


def ax_diff_max_lines() -> int:
    try:
        return max(1, min(200, int(cu_config_value("ax_diff_max_lines", 50))))
    except (TypeError, ValueError):
        return 50


def ax_max_elements_bound() -> int:
    try:
        return max(1, min(2000, int(cu_config_value("ax_max_elements", 200))))
    except (TypeError, ValueError):
        return 200


def scoped_session_key(session_id: Any) -> str:
    sid = str(session_id or "")
    return sid if get_hermes_home_override() is None else f"{sid}@{hermes_home_key()}"


def ax_target_key(session_id: Any, backend: Any, cap: Any = None) -> tuple[Any, ...]:
    pid = window_id = None
    target = getattr(backend, "_last_target", None)
    if isinstance(target, dict):
        pid, window_id = target.get("pid"), target.get("window_id")
    if (pid is None or window_id is None) and cap is not None:
        for element in getattr(cap, "elements", None) or ():
            p, w = getattr(element, "pid", None), getattr(element, "window_id", None)
            if p is not None or w is not None:
                pid = pid if pid is not None else p
                window_id = window_id if window_id is not None else w
                break
    return (scoped_session_key(session_id), pid, window_id)


def store_ax_map(key: tuple[Any, ...], mapping: dict[str, str]) -> None:
    with _AX_MAP_LOCK:
        _LAST_AX_MAP[key] = dict(mapping)
        _LAST_AX_MAP.move_to_end(key)
        while len(_LAST_AX_MAP) > _LAST_AX_MAP_MAX:
            _LAST_AX_MAP.popitem(last=False)


def get_ax_map(key: tuple[Any, ...]) -> dict[str, str]:
    with _AX_MAP_LOCK:
        return dict(_LAST_AX_MAP.get(key) or {})


def record_ax_map(cap: Any, session_id: Any, backend: Any) -> None:
    if getattr(cap, "mode", "") not in ("ax", "som"):
        return
    store_ax_map(ax_target_key(session_id, backend, cap), map_from_elements(getattr(cap, "elements", None)))


def record_full_frame(cap: Any, session_id: Any, backend: Any) -> None:
    if not getattr(cap, "png_b64", None):
        return
    key = scoped_session_key(session_id)
    target = getattr(backend, "_last_target", None)
    with _AX_MAP_LOCK:
        _LAST_FULL_FRAME[key] = {
            "cap": cap,
            "pid": target.get("pid") if isinstance(target, dict) else None,
            "window_id": target.get("window_id") if isinstance(target, dict) else None,
        }
        _LAST_FULL_FRAME.move_to_end(key)
        while len(_LAST_FULL_FRAME) > _LAST_FULL_FRAME_MAX:
            _LAST_FULL_FRAME.popitem(last=False)


def get_full_frame(session_id: Any) -> Optional[dict[str, Any]]:
    key = scoped_session_key(session_id)
    with _AX_MAP_LOCK:
        entry = _LAST_FULL_FRAME.get(key)
        return dict(entry) if isinstance(entry, dict) else None


def clear_session_ax_state(session_id: Optional[str] = None) -> None:
    with _AX_MAP_LOCK:
        if session_id is None:
            _LAST_AX_MAP.clear()
            _LAST_FULL_FRAME.clear()
            return
        key = scoped_session_key(session_id)
        for existing in [k for k in _LAST_AX_MAP if k and k[0] == key]:
            _LAST_AX_MAP.pop(existing, None)
        _LAST_FULL_FRAME.pop(key, None)


def result_looks_like_error(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("error")) or result.get("ok") is False
    if isinstance(result, str):
        with contextlib.suppress(json.JSONDecodeError, TypeError):
            parsed = json.loads(result)
            if isinstance(parsed, dict):
                return bool(parsed.get("error")) or parsed.get("ok") is False
    return False


def post_action_ax_diff(backend: Any, session_id: Any, fence: Callable[[], None]) -> str:
    """Take a lightweight ``mode="ax"`` recapture and diff it against the cached map ("" when skipped)."""
    if not semantic_diff_enabled():
        return ""
    key = ax_target_key(session_id, backend)
    prev = get_ax_map(key)
    if not prev or len(prev) > ax_max_elements_bound():
        return ""
    try:
        exact = {k: (getattr(backend, "_last_target", None) or {}).get(k) for k in ("pid", "window_id")}
        cap = backend.capture(
            mode="ax",
            **(exact if None not in exact.values() else {"app": getattr(backend, "_last_app", None)}),
        )
    except Exception:
        logger.debug("computer_use semantic diff capture failed", exc_info=True)
        return ""
    fence()
    cur = map_from_elements(getattr(cap, "elements", None))
    store_ax_map(key, cur)
    return diff(prev, cur, max_lines=ax_diff_max_lines())


def attach_diff(result: Any, diff_text: str) -> Any:
    """Attach a non-empty semantic AX diff onto a JSON string or multimodal tool result."""
    if not diff_text:
        return result
    if isinstance(result, dict):
        result["diff"] = diff_text
        if result.get("_multimodal"):
            suffix = "\n\nAX diff:\n" + diff_text
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], dict):
                content[0]["text"] = str(content[0].get("text") or "") + suffix
            result["text_summary"] = str(result.get("text_summary") or "") + suffix
        return result
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            return result
        if isinstance(parsed, dict):
            parsed["diff"] = diff_text
            return json.dumps(parsed)
    return result
