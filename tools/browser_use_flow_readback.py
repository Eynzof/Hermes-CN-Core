"""Readback shape validation, decimal normalization and goal confirmation."""

from __future__ import annotations

import json
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any

from tools.browser_use_contract import ContractError, validate_readback_values
from tools.browser_use_flow_receipt import redact_text

_DECIMAL_RE = re.compile(r"-?(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.[0-9]+)?")


def readback_key(text: str) -> Any:
    """Exact decimal equality for plain decimals (180 == 180.00); keep IDs/%/units verbatim."""
    number = text.strip()
    if _DECIMAL_RE.fullmatch(number):
        try:
            return Decimal(number.replace(",", ""))
        except InvalidOperation:
            return text
    return text


def required_readback_list(flow: dict) -> list[str]:
    cells = flow.get("required_cells") or []
    rb = flow.get("readback") or {}
    out, seen = [], set()
    for c in cells:
        key = str(c)
        if key not in rb and key not in seen:
            out.append(key)
            seen.add(key)
    return out


def readback_reminder(flow: dict) -> dict:
    cells = required_readback_list(flow)
    goals = [str(g) for g in (flow.get("pending_goals") or {})]
    if cells:
        out = {"readback_required": [redact_text(c) for c in cells[-32:]]}
        if len(cells) > 32:
            out["pending_count"] = len(cells)
        return out
    if goals:
        out = {"readback_suggested": [redact_text(g) for g in goals[-3:]]}
        if len(goals) > 3:
            out["pending_count"] = len(goals)
        return out
    return {}


def _confirm_goals(flow: dict, values: dict) -> list[str]:
    pending = flow.get("pending_goals") or {}
    unobs = flow.get("unobserved_text") or {}
    if not pending:
        return []

    work_fields = {g: list(unobs.get(g) or []) for g in pending}
    row_cells = set(flow.get("required_cells") or [])
    remaining = Counter(
        v for k, v in values.items()
        if isinstance(v, str) and k not in pending and k not in row_cells
    )
    unmatched = []
    for g in pending:
        if g in values:
            continue
        for text in work_fields[g].copy():
            if remaining[text]:
                work_fields[g].remove(text)
                remaining[text] -= 1
            else:
                unmatched.append((g, text))

    formatted = Counter(readback_key(t) for t in remaining.elements())
    for g, text in unmatched:
        k = readback_key(text)
        if formatted[k]:
            work_fields[g].remove(text)
            formatted[k] -= 1

    ack = []
    for g in list(pending):
        label_hit = g in values
        consumed_all = bool(unobs.get(g)) and work_fields[g] == []
        if label_hit or consumed_all:
            ack.append(g)
            pending.pop(g, None)
            unobs.pop(g, None)
    flow["pending_goals"] = pending
    flow["unobserved_text"] = unobs
    return sorted(ack)


def apply_readback_to_flow(flow: dict, values: dict) -> tuple[bool, list[str]]:
    """Validate shape + cumulative size, merge values and confirm goals. Raises ContractError."""
    clean = validate_readback_values(values)
    merged = {**(flow.get("readback") or {}), **clean}
    if len(json.dumps(merged, ensure_ascii=False)) > 16000:
        raise ContractError("invalid_readback", "Cumulative readback ledger exceeds 16000 characters")
    changed = merged != (flow.get("readback") or {})
    flow["readback"] = merged
    ack = _confirm_goals(flow, clean)
    return changed, ack


def record_goal_for_batch(flow: dict, *, goal: str | None, report: dict, status: str) -> None:
    """Register batch goal after a fully completed program per OAW-equivalent rules."""
    goal_text = (goal or "").strip()
    if not goal_text or status != "completed" or len(goal_text) > 200:
        return
    actions = report.get("actions") or {}
    if not (set(actions) - {"wait", "scroll"}):
        return
    typed_non_temp = [t for t in (report.get("typed") or []) if isinstance(t, str)]
    edited = bool(typed_non_temp) or "upload" in actions or "drag" in actions
    temporary_input = bool(report.get("temporary_input"))
    if not (edited or not temporary_input):
        return
    pending = flow.setdefault("pending_goals", {})
    prev = bool(pending.get(goal_text, False))
    pending[goal_text] = bool(prev or edited)
    if typed_non_temp:
        unobs = flow.setdefault("unobserved_text", {})
        existing = list(unobs.get(goal_text) or [])
        unobs[goal_text] = (existing + typed_non_temp)[-200:]
