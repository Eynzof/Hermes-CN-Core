"""[CN-fork] P-242. The reasoning projection of an SDK request, after extra_body wins.

Walk known request paths only. History, tool schemas, credentials and replay carriers
never enter the projection. Rewrites also edit shadowed SDK values, or removing a late
override would silently uncover the original rejected value.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent.reasoning.cache import Route
from agent.reasoning.rejections import Rejection
from agent.reasoning_effort import EFFORT_LADDER

_LEVELS = (
    "reasoning_effort", "reasoning.effort", "chat_template_kwargs.reasoning_effort",
    "output_config.effort", "_reasoning_config.effort", "thinking_level", "thinkingLevel",
    "additionalModelRequestFields.reasoningConfig.maxReasoningEffort",
    "additionalModelRequestFields.output_config.effort",
)
_SWITCHES = ("reasoning.enabled", "_reasoning_config.enabled", "enable_thinking",
             "chat_template_kwargs.enable_thinking", "think")
_TYPES = ("thinking.type", "additionalModelRequestFields.thinking.type",
          "additionalModelRequestFields.reasoningConfig.type")
_OTHER = ("thinking.budget_tokens", "additionalModelRequestFields.thinking.budget_tokens",
          "thinking_budget", "thinkingBudget", "reasoning.context", "reasoning.summary",
          "thinking.display", "additionalModelRequestFields.thinking.display", "thinking_summaries")
_GOOGLE = ("generationConfig.thinkingConfig", "thinkingConfig", "thinking_config",
           "google.thinking_config", "extra_body.google.thinking_config")
_GOOGLE_LEVELS = tuple(f"{p}.{k}" for p in _GOOGLE for k in ("thinking_level", "thinkingLevel"))
_GOOGLE_OTHER = tuple(f"{p}.{k}" for p in _GOOGLE for k in
                      ("thinking_budget", "thinkingBudget", "include_thoughts", "includeThoughts"))
LEVELS = (*_LEVELS, *_GOOGLE_LEVELS, "verbosity")
_PATHS = (*_LEVELS, *_GOOGLE_LEVELS, *_SWITCHES, *_TYPES, *_OTHER, *_GOOGLE_OTHER)
_PARTS = {path: path.split(".") for path in (*_PATHS, "verbosity")}
_MISSING = object()


@dataclass(frozen=True)
class Action:
    """An action without a level explicitly omits the rejected control."""
    level: str | None = None
    context_only: bool = False
    keep_toggle: bool = False


def _get(body, path):
    for key in _PARTS[path]:
        if not isinstance(body, dict) or key not in body:
            return _MISSING
        body = body[key]
    return body


def _set(body, parts, value):
    key, *tail = parts
    out = body.copy()
    if tail:
        value = _set(body.get(key, {}), tail, value)
        if not value:
            value = _MISSING
    if value is _MISSING:
        out.pop(key, None)
    else:
        out[key] = value
    return out


def _paths(route: Route):
    # Only the OpenRouter Claude adapter encodes an effort as verbosity.
    if route.provider == "openrouter" and "claude" in route.model.lower():
        return (*_PATHS, "verbosity")
    return _PATHS


def projection(body: dict, route: Route) -> dict[str, Any]:
    """Logical paths after the SDK merges extra_body, retaining scalar type and absence."""
    result = {}
    for root in (body, body.get("extra_body")):
        if not isinstance(root, dict):
            continue
        for path in _paths(route):
            value = _get(root, path)
            if value is not _MISSING:
                result[path] = value
    return result


def fingerprint(controls: dict) -> int:
    return hash(tuple(sorted((path, type(value), repr(value)) for path, value in controls.items())))


def effort(controls: dict) -> str | None:
    for path, value in controls.items():
        if (path in _SWITCHES and value is False) or (path in _TYPES and value == "disabled"):
            return "none"
    for path in LEVELS:
        value = str(controls.get(path, "")).lower()
        if value in EFFORT_LADDER:
            return value
    return None


def corresponds(fact: Rejection, controls: dict) -> bool:
    """A relay can translate top-level effort to a template field or reasoning.effort."""
    if not controls:
        return False
    field = fact.field
    if field == "reasoning.context":
        return field in controls
    if fact.required or fact.conflict:
        return True
    if field in {"reasoning_effort", "chat_template_kwargs.reasoning_effort", "reasoning.effort", "output_config.effort"}:
        return any(k in LEVELS for k in controls) or "_reasoning_config.enabled" in controls
    if field == "reasoning":
        return any(k.startswith(("reasoning.", "_reasoning_config.")) for k in controls)
    if field == "thinking" and "_reasoning_config.enabled" in controls:
        return True
    # Google's shim uses snake_case before REST serialization and camelCase on the wire.
    token = field.replace("_", "")
    for path in controls:
        normalized = path.lower().replace("_", "")
        if token in normalized.split(".") or normalized.endswith("." + token) or normalized == token:
            return True
    return False


def _change(root: dict, route: Route, action: Action) -> dict:
    out = root
    for path in _paths(route):
        old = _get(root, path)
        if old is _MISSING or (action.context_only and path != "reasoning.context"):
            continue
        if action.keep_toggle and path == "thinking.type":
            continue
        if action.level is None:
            out = _set(out, _PARTS[path], _MISSING)
        elif path in LEVELS:
            level = action.level.upper() if str(old).isupper() else action.level
            out = _set(out, _PARTS[path], level)
        elif path in _SWITCHES and old is False:
            out = _set(out, _PARTS[path], True)
            if path.endswith(".enabled"):
                out = _set(out, [*(_PARTS[path][:-1]), "effort"], action.level)
        elif path in _TYPES and old == "disabled":
            out = _set(out, _PARTS[path], "enabled")
    return out


def apply(body: dict, route: Route, action: Action) -> dict:
    out = _change(body, route, action)
    extra = out.get("extra_body")
    if isinstance(extra, dict):
        changed = _change(extra, route, action)
        if changed is not extra:
            out = _set(out, ["extra_body"], changed or _MISSING)
    return out
