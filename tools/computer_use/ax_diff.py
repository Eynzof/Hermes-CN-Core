"""Semantic before/after AX diff for computer_use (MiniMax-Code M5, analyze.md §M5.2).

Pure functions over the capture element list / the per-session AX map: compact, deterministic
model-facing lines keyed by the capture's element refs (``e1``..``eN``):

    ~ e1: label "Old Title" -> "New Title"
    + e98 entry "User ID" [actions=[activate]]
    - e42 button "Loading..."
    ... (N more changes truncated)

No raw backend ids (they change between captures); the element ref/index and role/name/state
signature are the stable identity.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

_REF_DIGITS_RE = re.compile(r"(\d+)")
_STATE_KEYS = ("value", "checked", "disabled", "expanded", "selected", "actions")


def _field(element: Any, name: str, default: Any = "") -> Any:
    if isinstance(element, Mapping):
        return element.get(name, default)
    return getattr(element, name, default)


def ref_of(element: Any) -> str:
    """Stable short ref of a capture element (``e<index>``), else a deterministic fallback."""
    index = _field(element, "index", None)
    if isinstance(index, int) and not isinstance(index, bool):
        return f"e{index}"
    raw = str(_field(element, "ref", "") or _field(element, "element_id", "") or "").strip()
    return raw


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


def _ref_sort_key(ref: str) -> tuple:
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
    changed: list[str] = []
    for ref in sorted(set(prev) & set(cur), key=_ref_sort_key):
        if prev[ref] != cur[ref]:
            changed.append(f"~ {ref}: {_render_change(prev[ref], cur[ref])}")
    added = [f"+ {ref} {cur[ref]}" for ref in sorted(set(cur) - set(prev), key=_ref_sort_key)]
    removed = [f"- {ref} {prev[ref]}" for ref in sorted(set(prev) - set(cur), key=_ref_sort_key)]
    lines = changed + added + removed
    if not lines:
        return ""
    if len(lines) > limit:
        omitted = len(lines) - limit
        lines = lines[:limit] + [f"... ({omitted} more changes truncated)"]
    return "\n".join(lines)
