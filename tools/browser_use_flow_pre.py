"""Pre-lock visual parameter validation (zero browser/subprocess side effects)."""

from __future__ import annotations

import re
from typing import Any, Optional

from tools.browser_use_contract import ContractError, validate_readback_values
from tools.registry import tool_error

_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_FINAL_STATUSES = ("completed", "partial", "blocked")


def no_code_allowed(readback: Any, final_result: Any) -> bool:
    if isinstance(readback, dict) and bool(readback):
        return True
    return final_result is not None


def _param_shape_error(code: str, session: str, goal: Any, readback: Any, save: Any,
                       save_requested: Any, todo: Any, final_result: Any, code_text: str) -> Optional[dict]:
    if session and (not isinstance(session, str) or not _SESSION_NAME_RE.match(session)):
        return {"msg": (f"Invalid session name {session!r}: use 1-64 letters, digits, "
                        "dashes, or underscores (e.g. 'r7k2')."), "plain": True}
    if goal is not None and (not isinstance(goal, str) or len(goal) > 200):
        return {"code": "invalid_args", "status": "rejected", "msg": "goal must be a string <=200 characters"}
    if type(save) is not bool or type(save_requested) is not bool:
        return {"code": "invalid_args", "status": "rejected", "msg": "save and save_requested must be booleans"}
    if todo is not None and (not isinstance(todo, str) or len(todo) > 480):
        return {"code": "invalid_args", "status": "rejected", "msg": "todo must be a string <=480 characters"}
    fr_err = _final_result_shape_error(final_result, code_text)
    if fr_err:
        return fr_err
    if readback is not None:
        try:
            validate_readback_values(readback)
        except ContractError as exc:
            return {"code": "invalid_readback", "status": "rejected", "msg": str(exc)}
    return None


def _final_result_shape_error(final_result: Any, code_text: str) -> Optional[dict]:
    if final_result is None:
        return None
    if not isinstance(final_result, dict):
        return {"code": "invalid_args", "status": "rejected", "msg": "final_result must be an object"}
    status = final_result.get("status")
    if status not in _FINAL_STATUSES or set(final_result) - {"status", "explanation"}:
        return {"code": "invalid_args", "status": "rejected",
                "msg": "final_result accepts status (completed|partial|blocked) and optional explanation only"}
    explanation = final_result.get("explanation")
    if explanation is not None and (not isinstance(explanation, str) or len(explanation) > 4000):
        return {"code": "invalid_args", "status": "rejected", "msg": "final_result.explanation must be <=4000 chars"}
    if (code_text or "").strip() != "":
        return {"code": "final_result_with_code", "status": "rejected",
                "msg": "final_result is only allowed together with code='' (zero side effects on report)."}
    return None


def visual_entry_refusal(code: str, *, session: str = "", goal: Any = None, readback: Any = None,
                         save: Any = False, save_requested: Any = False, todo: Any = None,
                         final_result: Any = None) -> Optional[str]:
    """Return a ready tool_error string on refusal, else None (never starts subprocess)."""
    from tools.browser_use_cli import _no_code_error
    from tools.hosted_tool_policy import hosted_tool_refusal

    hosted = hosted_tool_refusal("browser_exec")
    if hosted:
        return tool_error(hosted)
    shape = _param_shape_error(code, session or "", goal, readback, save, save_requested, todo, final_result, code or "")
    if shape:
        if shape.get("plain"):
            return tool_error(shape["msg"])
        return tool_error(shape["msg"], code=shape["code"], status=shape["status"], commands=0)
    nc = _no_code_error(code or "", allow_blank=no_code_allowed(readback, final_result))
    if nc:
        return tool_error(nc)
    return None
