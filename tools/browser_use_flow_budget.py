"""Closeout budget formula, save reservation and progress/cycle/stall hints."""

from __future__ import annotations

import hashlib
from typing import Any, Optional


SAVE_RESERVE_HINT = (
    "Finish required inputs before saving. Last requests are for the requested save "
    "or honest final_result only. Do not batch edits on the last request."
)
CADENCE_HINT = "Batch aligned text rows before scrolling. Allow requests for pickers and requested save."
CLOSEOUT_NOW_HINT = "Close out now. Use save=True only if requested and ready, otherwise report final_result honestly."
FINISH_EDITS_HINT = "Finish required edits and skip repeated checks. Reserve the last requests for requested save and final_result."

PROGRESS_SAME_PROGRAM_HINT = (
    "Same program, unchanged view. Do not replay it unchanged; inspect the page or choose a different action."
)
PROGRESS_CYCLE_HINT = (
    "Repeated view. Check visible values in the current screenshot and change strategy instead of cycling."
)
PROGRESS_REVIEW_HINT = (
    "Reuse values already verified from earlier screenshots and finish remaining fields; avoid re-checking confirmed values."
)
PROGRESS_STALLED_HINT = "Actions produced no visible page change; check focus/page state before repeating."

RESERVED_SAVE_MESSAGE = (
    "Save reserved. Use save=True only if requested and ready, otherwise report final_result honestly with code=''."
)


def code_digest(code: str) -> str:
    return hashlib.sha256((code or "").encode("utf-8")).hexdigest()


def _ints(limit: Any, used: Any) -> tuple[int, int]:
    try:
        return max(0, int(limit or 0)), max(0, int(used or 0))
    except (TypeError, ValueError):
        return 0, 0


def _save_branch_applies(limit: int, remaining: int, save_requested: bool) -> bool:
    return bool(limit >= 60 and save_requested and remaining <= min(40, limit // 3))


def _cadence_branch_applies(limit: int, used: int) -> bool:
    return bool(limit >= 60 and used in {limit // 3, limit // 2, 3 * limit // 4})


def _base_reserve(limit: int) -> int:
    return min(3, max(1, limit // 20))


def closeout_budget(limit: Any, used: Any, save_requested: bool = False) -> dict:
    """Exact closeout budget dict; {} outside budget, in silence period or at exhaustion."""
    limit_i, used_i = _ints(limit, used)
    if limit_i <= 0 or used_i >= limit_i:
        return {}
    remaining = limit_i - used_i
    if _save_branch_applies(limit_i, remaining, bool(save_requested)):
        return {"requests_left": remaining, "reserved": min(3, remaining), "hint": SAVE_RESERVE_HINT}
    if _cadence_branch_applies(limit_i, used_i):
        return {"requests_left": remaining, "reserved": min(3, remaining), "hint": CADENCE_HINT}
    if remaining > max(2, min(24, limit_i // 5)):
        return {}
    reserve = min(remaining, _base_reserve(limit_i))
    hint = CLOSEOUT_NOW_HINT if remaining <= _base_reserve(limit_i) else FINISH_EDITS_HINT
    return {"requests_left": remaining, "reserved": reserve, "hint": hint}


def budget_snapshot(limit: Any, used: Any, save_requested: bool = False) -> Optional[dict]:
    """Batch-pre snapshot for page.budget(): requests_left/reserved always present when limit>0."""
    limit_i, used_i = _ints(limit, used)
    if limit_i <= 0:
        return None
    remaining = max(0, limit_i - used_i)
    if _save_branch_applies(limit_i, remaining, bool(save_requested)) or _cadence_branch_applies(limit_i, used_i):
        reserved = min(3, remaining)
    else:
        reserved = min(remaining, _base_reserve(limit_i))
    return {"requests_left": remaining, "reserved": reserved}


def save_reserved_hit(*, flow_save_requested: bool, save: bool, code: str, limit: int, used: int) -> bool:
    if not flow_save_requested or save or limit < 60:
        return False
    if not (code or "").strip():
        return False
    return used > limit - 3


def repeated_in_closeout_hit(*, budget: dict, save: bool, code: str, flow: dict, code_hash: str) -> bool:
    if not budget or save or not (code or "").strip():
        return False
    if budget.get("requests_left") != budget.get("reserved"):
        return False
    pix = (flow.get("frame") or {}).get("pixel_sha256")
    if not pix:
        return False
    pairs = flow.get("recent_pairs") or []
    count = sum(1 for p in pairs if isinstance(p, list) and len(p) == 2 and p[0] == code_hash and p[1] == pix)
    return count >= 2


def _reset_signal_state(state: dict, *, clear_edited: bool = False) -> None:
    state["unchanged"] = []
    state["views"] = []
    state["stalled"] = 0
    state["review_turns"] = 0
    if clear_edited:
        state["edited"] = False


def record_progress(flow: dict, *, code_hash: str, commands: int, actions: dict, image_changed: bool,
                    url_changed: bool, dialog_changed: bool, viewport_changed: bool,
                    pixel_sha256: Optional[str], non_temp_edit: bool, save: bool, succeeded: bool,
                    readback_changed: bool = False) -> dict:
    """Update flow['progress_state'] and return non-empty progress hint dict."""
    st = flow.setdefault("progress_state", {})
    st.setdefault("unchanged", [])
    st.setdefault("views", [])
    st.setdefault("stalled", 0)
    st.setdefault("edited", False)
    st.setdefault("review_turns", 0)

    action_set = set(actions or {})
    failed_or_hard_change = (not succeeded) or save or url_changed or dialog_changed or viewport_changed
    if failed_or_hard_change:
        _reset_signal_state(st, clear_edited=True)
    elif readback_changed:
        _reset_signal_state(st, clear_edited=False)

    no_effect = not image_changed and not url_changed and not dialog_changed
    stall_due = False
    if commands > 0 and action_set and action_set <= {"click", "scroll", "wait"} and no_effect:
        st["stalled"] = int(st.get("stalled") or 0) + 1
        stall_due = st["stalled"] % 4 == 0

    unchanged = list(st.get("unchanged") or [])
    if image_changed or url_changed:
        unchanged = []
    elif action_set and action_set <= {"click", "scroll", "wait"} and pixel_sha256:
        unchanged.append([code_hash, pixel_sha256])
    unchanged = unchanged[-6:]
    st["unchanged"] = unchanged

    if non_temp_edit:
        st["edited"] = True
        st["review_turns"] = 0
    elif st.get("edited") and not (failed_or_hard_change or readback_changed):
        st["review_turns"] = int(st.get("review_turns") or 0) + 1

    cycle = False
    if commands > 0 and (action_set - {"wait"}) and pixel_sha256:
        views = list(st.get("views") or []) + [pixel_sha256]
        st["views"] = views[-24:]
        cycle = st["views"].count(pixel_sha256) >= 3

    repeated = no_effect and sum(1 for p in unchanged if p == [code_hash, pixel_sha256]) >= 2
    return _progress_hint_dict(st, repeated=repeated, cycle=cycle, stall_due=stall_due)


def _progress_hint_dict(st: dict, *, repeated: bool, cycle: bool, stall_due: bool) -> dict:
    out: dict[str, Any] = {}
    if repeated:
        out["repeated"] = True
    if cycle:
        out["cycle"] = True
    rt = int(st.get("review_turns") or 0)
    if rt > 0:
        out["review_turns"] = rt
    hint = _select_hint(st, repeated, cycle, stall_due)
    if hint:
        out["hint"] = hint
    return out


def _select_hint(st: dict, repeated: bool, cycle: bool, stall_due: bool) -> str:
    if repeated:
        return PROGRESS_SAME_PROGRAM_HINT
    if cycle:
        return PROGRESS_CYCLE_HINT
    rt = int(st.get("review_turns") or 0)
    if rt >= 5 and rt % 5 == 0:
        return PROGRESS_REVIEW_HINT
    if stall_due:
        return PROGRESS_STALLED_HINT
    return ""
