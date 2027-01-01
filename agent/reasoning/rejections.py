"""Read provider validation facts without inspecting reflected messages, schemas or request bodies."""
from __future__ import annotations

import json
import re
from typing import NamedTuple

from agent.reasoning_effort import rejection_listed_efforts


class Rejection(NamedTuple):
    field: str
    levels: tuple[str, ...] = ()
    required: bool = False
    v41: bool = False
    conflict: bool = False
    structured: bool = False


_FIELD = re.compile(
    r"(?<![\w./-])(?:reasoning_effort|reasoning(?:\.effort|\.context)?|thinking(?:\.type|_?config|_?budget|_?level)?"
    r"|think|enable_thinking|output_config\.effort|chat_template_kwargs\.(?:reasoning_effort|enable_thinking)"
    r"|reasoningconfig\.maxreasoningeffort|verbosity)(?![\w/-]|\.\w)(?!\s+models?\b)"
)
_PARAM = re.compile(r"""['"]param['"]\s*:\s*['"]([^'"]+)['"]""")
_NEGATIVE = re.compile(
    r"\b(?:tools?|tool_calls?|tool_choice|tool_schema|tool_arguments|function(?:s| calling)?|arguments|schema|properties|messages|"
    r"message history|request body|low-latency|signature|encrypted_content|reasoning_content|image|workspace|policy|permission|guardrail|context[_ ](?:length|window|overflow))\b"
    r"|unsupported levels?\s*[:=]|not supported\s*[:=]\s*\[|(?:must|should) be ['\"]?none['\"]? (?:when|if)\b"
)
_OTHER_FIELD = re.compile(
    r"\b(?:temperature|top_p|top_k|max_tokens|response_format|stop|frequency_penalty|stream_options)\b"
)
_UNSUPPORTED = re.compile(
    r"\b(?:unknown (?:parameter|field|argument|name)|unrecognized (?:request argument|parameter|field)|"
    r"invalid parameter|extra inputs are not permitted|unsupported(?: parameter)?|"
    r"""invalid\s+(?:value\s+(?:['"`][^'"`\r\n]{1,64}['"`]\s+)?for\s+(?:parameter\s+)?)?"""
    rf"""['"`]?{_FIELD.pattern}|{_FIELD.pattern}['"`]?\s+is invalid|"""
    r"not supported|does(?: not|n't) support|is deprecated for this model|unexpected keyword argument|not permitted)\b"
)
_REQUIRED = re.compile(r"mandatory|can(?:not|'t) be (?:disabled|turned off)|must be enabled|is required|always enabled")
_CONFLICT = re.compile(r"conflicting values|both provided|mutually exclusive|cannot be used together")
_V41 = re.compile(r"\bdeepseek[ -]v4[.-]1(?![\w.])")
_PREFIXES = ("body.", "request.", "extra_body.", "additionalmodelrequestfields.", "generationconfig.", "google.")


def _control(path: str) -> str:
    name = path.lower().strip()
    for prefix in _PREFIXES:
        name = name.removeprefix(prefix)
    if name in {"thinkingconfig.thinkinglevel", "thinkingconfig.thinkingbudget",
                "thinking_config.thinking_level", "thinking_config.thinking_budget",
                "thinking.budget_tokens", "reasoning.enabled", "reasoningconfig"}:
        return name
    return name if _FIELD.fullmatch(name) else ""


def _violations(error: dict):
    for item in (error.get("detail"), error.get("details")):
        if not isinstance(item, list):
            continue
        for detail in item[:16]:
            if isinstance(detail, dict):
                loc = detail.get("loc")
                if isinstance(loc, list) and loc:
                    yield ".".join(map(str, loc)), detail
                yield from _field_violations(detail)
    yield from _field_violations(error)


def _field_violations(error: dict):
    items = error.get("fieldViolations")
    if isinstance(items, list):
        for violation in items[:16]:
            if isinstance(violation, dict) and violation.get("field"):
                yield str(violation["field"]), violation


def _provider_error(error: dict) -> dict:
    """Unwrap one bounded OpenRouter error. Never scan serialized request data for fields."""
    metadata = error.get("metadata")
    raw = metadata.get("raw") if isinstance(metadata, dict) else None
    if not isinstance(raw, str) or len(raw) > 16384:
        return {}
    try:
        inner = json.loads(raw)
    except (ValueError, RecursionError):
        return {} if raw.lstrip().startswith(("{", "[")) else {"message": raw}
    if isinstance(inner, str):
        return {"message": inner}
    return inner if isinstance(inner, dict) else {}


def _message(data: dict) -> str:
    for key in ("message", "msg", "description", "detail", "error"):
        value = data.get(key)
        if key == "detail" and isinstance(value, dict):
            value = value.get("message")
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _listed(data: dict) -> tuple[str, ...]:
    listed = next((data[k] for k in ("supported", "allowed", "allowed_values", "enum")
                   if isinstance(data.get(k), list)), [])
    return rejection_listed_efforts(f'"supported": {listed[:16]}') if listed else ()


def _facts(body: dict, fallback: str, *, unwrap: bool = True) -> tuple[str, str, tuple[str, ...]]:
    nested = body.get("error")
    error = nested if isinstance(nested, dict) else body
    path = error.get("param") or body.get("param")
    details = list(_violations(error))
    if any(not _control(field) for field, _ in details):
        return "unrelated", "", ()
    data = error
    if not path and details:
        path, data = details[0]
    elif not path and isinstance(error.get("detail"), dict):
        path = error["detail"].get("param")
    code = error.get("error_code") or error.get("code")
    if not path and code == "invalid_reasoning_effort":
        path = "reasoning_effort"
    # Exception text can include the request. Use it only when there is no structured body.
    msg = _message(data) if body else fallback
    if unwrap and msg.strip().lower() == "provider returned error" and (not path or _control(str(path))):
        field, text, levels = _facts(_provider_error(error), "", unwrap=False)
        return field or str(path or ""), text, levels
    return str(path or ""), msg[:4096].lower(), _listed(data)


def rejection(body: dict, fallback: str = "") -> Rejection | None:
    """Parse a validation error after HTTP status resolution. A structured path is authoritative."""
    path, text, levels = _facts(body, fallback)
    if _NEGATIVE.search(text) or (not path and _OTHER_FIELD.search(text)):
        return None
    param = _PARAM.search(text)
    if not path and param:
        path = param[1]
    if path:
        field = _control(path)
        if not field:
            return None
        near = text
    else:
        token = _FIELD.search(text)
        if token is None:
            return Rejection("reasoning_effort") if "invalid_reasoning_effort" in text else None
        field = token[0]
        near = text[max(0, token.start() - 64):token.end() + 160]
    required = bool(_REQUIRED.search(near))
    conflict = bool(_CONFLICT.search(near))
    levels = levels or rejection_listed_efforts(near)
    if not (path or levels or required or conflict or _UNSUPPORTED.search(near)):
        return None
    return Rejection(field, levels, required, bool(_V41.search(near)), conflict, bool(path))
