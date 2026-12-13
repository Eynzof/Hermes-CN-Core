"""Tool-argument type coercion: repair string-typed values the model emitted against a tool's JSON Schema.

Models emit "42" for integers, "true" for booleans, JSON-encoded strings for
arrays/objects (also nested inside containers), and bare scalars where an array
is expected (wrapped in a one-element list). Coercion is schema-guided and
conservative: originals are kept whenever a repair is not unambiguous.
"""

import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Optional

from tools.registry import registry
from tools.schema_sanitizer import resolve_local_schema_ref

# Logger name kept as "model_tools": these messages were always emitted under
# that name and log-based tooling filters on it.
logger = logging.getLogger("model_tools")


def coerce_tool_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Coerce string-typed args to their JSON-Schema types; originals kept on failure."""
    if not args or not isinstance(args, dict):
        return args

    schema = registry.get_schema(tool_name)
    parameters = (schema or {}).get("parameters") or {}
    properties = parameters.get("properties")
    if not properties:
        return args

    # The model saw the SANITIZED schema (provider-illegal property keys were
    # renamed); map those keys back to the registry's wire names first.
    try:
        from tools.schema_sanitizer import unrename_tool_args
        args = unrename_tool_args(parameters, args)
    except Exception:  # pragma: no cover — never break dispatch
        pass

    for key, value in list(args.items()):
        prop_schema = properties.get(key)
        if not prop_schema:
            continue
        prop_schema = resolve_local_schema_ref(prop_schema, parameters)
        expected = prop_schema.get("type") or _union_branch_types(prop_schema, parameters)
        is_container = isinstance(value, (list, tuple))

        # Bare non-list value for an array schema. Strings go through
        # _coerce_value first so a JSON-encoded array is parsed and a nullable
        # "null" becomes None (not ["null"]). None itself is preserved: the tool's
        # own default handling decides between "omit" and "empty list".
        if expected == "array" and value is not None and not is_container:
            if isinstance(value, str):
                coerced = _coerce_value(value, expected, schema=prop_schema)
                if coerced is not value:
                    args[key] = coerced
                    continue
                if value.strip().startswith("["):
                    logger.warning("coerce_tool_args: %s.%s looks like a JSON array string "
                                   "but could not be parsed — model may have emitted a "
                                   "JSON-encoded string instead of a native array. "
                                   "Falling back to single-element list.", tool_name, key)
                args[key] = [value]
                logger.info("coerce_tool_args: wrapped bare string in list for %s.%s", tool_name, key)
                continue
            args[key] = [value]
            logger.info("coerce_tool_args: wrapped bare %s in list for %s.%s", type(value).__name__, tool_name, key)
            continue

        if not isinstance(value, str):
            # Native container: still normalize JSON-encoded elements/sub-fields.
            if (expected == "array" and is_container) or (expected == "object" and isinstance(value, dict)):
                args[key] = _normalize_json_strings_for_schema(
                    value, prop_schema, root_schema=parameters
                )
            continue
        if not expected and not _schema_allows_null(prop_schema):
            continue
        coerced = _coerce_value(value, expected, schema=prop_schema)
        if coerced is not value:
            args[key] = coerced
            if isinstance(coerced, (list, tuple, dict)):
                args[key] = _normalize_json_strings_for_schema(
                    coerced, prop_schema, root_schema=parameters
                )

    return args


def _union_branch_types(schema: dict, root_schema: Any) -> str | list | None:
    """Branch types of a type-less ``anyOf``/``oneOf`` property as the equivalent ``type`` list.

    A union with no top-level ``type`` (terminal ``notify: anyOf[boolean, array]``, a
    non-nullable MCP ``Union[bool, list[str]]``) otherwise yields ``expected=None`` and
    its string-typed values reach the handler uncoerced (#123345). Desugaring to a type
    list reuses the type-list machinery unchanged, so ``anyOf[X, Y]`` coerces exactly
    like ``type: [X, Y]``. Returns ``None`` (leave the value alone) when a branch has
    no plain scalar type (nested union, dangling/cyclic ``$ref``) or any branch accepts
    ``string``: the string is then already valid and must not be reinterpreted.
    """
    for union_key in ("anyOf", "oneOf"):
        branches = schema.get(union_key)
        if not isinstance(branches, list) or not branches:
            continue
        types: list[str] = []
        for branch in branches:
            branch_type = resolve_local_schema_ref(branch, root_schema).get("type") if isinstance(branch, dict) else None
            if not isinstance(branch_type, str) or branch_type == "string":
                return None
            types.append(branch_type)
        unique = list(dict.fromkeys(types))
        return unique[0] if len(unique) == 1 else unique
    return None


def _schema_accepts_kind(
    schema: Any,
    kind: str,
    root_schema: Any = None,
    seen_schema_ids: frozenset[int] = frozenset(),
) -> bool:
    """True when *schema* permits JSON type *kind* via ``type`` or any anyOf/oneOf/allOf branch."""
    if not isinstance(schema, dict):
        return False
    if id(schema) in seen_schema_ids:
        return False
    # Track this branch only: a recursive union must not hide its other alternatives.
    seen_schema_ids = seen_schema_ids | {id(schema)}
    if root_schema is None:
        root_schema = schema
    schema = resolve_local_schema_ref(schema, root_schema)
    t = schema.get("type")
    if t == kind or (isinstance(t, list) and kind in t):
        return True
    return any(isinstance(branches := schema.get(union_key), list) and any(_schema_accepts_kind(b, kind, root_schema, seen_schema_ids) for b in branches)
               for union_key in ("anyOf", "oneOf", "allOf"))


def _normalize_json_strings_for_schema(
    value: Any,
    schema: Any,
    root_schema: Any = None,
) -> Any:
    """Recursively parse JSON-encoded strings where the schema expects array/object.

    Schema-guided: a string is only parsed when its schema position expects a
    container, so legitimate JSON-looking ``type: string`` fields survive.
    Returns the same object when nothing changed (identity = cheap no-op check).

    Ported from cline/cline#11803, adapted to hermes-agent's coercion layer.
    """
    if not isinstance(schema, dict):
        return value
    if root_schema is None:
        root_schema = schema
    schema = resolve_local_schema_ref(schema, root_schema)

    if isinstance(value, str):
        trimmed = value.strip()
        expects_array = _schema_accepts_kind(schema, "array", root_schema)
        expects_object = _schema_accepts_kind(schema, "object", root_schema)
        if not ((expects_array and trimmed.startswith("[")) or (expects_object and trimmed.startswith("{"))):
            return value
        try:
            parsed = json.loads(trimmed)
        except (ValueError, TypeError):
            return value
        if not ((isinstance(parsed, list) and expects_array) or (isinstance(parsed, dict) and expects_object)):
            return value
        value = parsed

    if isinstance(value, list):
        items_schema = schema.get("items")
        if not isinstance(items_schema, dict):
            return value
        out = [
            _normalize_json_strings_for_schema(
                item, items_schema, root_schema=root_schema
            )
            for item in value
        ]
        return out if any(n is not o for n, o in zip(out, value)) else value

    if isinstance(value, dict):
        props = schema.get("properties")
        if not isinstance(props, dict):
            return value
        out = dict(value)
        for k, prop_schema in props.items():
            if k in value and isinstance(prop_schema, dict):
                out[k] = _normalize_json_strings_for_schema(
                    value[k], prop_schema, root_schema=root_schema
                )
        return out if any(out[k] is not v for k, v in value.items()) else value

    return value


def _coerce_value(value: str, expected_type, schema: dict | None = None):
    """Coerce string *value* to *expected_type* (str or union list); original on failure."""
    if _schema_allows_null(schema) and value.strip().lower() == "null":
        return None

    if isinstance(expected_type, list):
        return next((r for t in expected_type if (r := _coerce_value(value, t, schema=schema)) is not value), value)

    coercer = _SCALAR_COERCERS.get(expected_type)
    if coercer is not None:
        return coercer(value)
    return None if expected_type == "null" and value.strip().lower() == "null" else value


def _schema_allows_null(schema: dict | None) -> bool:
    """True when a JSON Schema fragment explicitly permits null."""
    if not isinstance(schema, dict):
        return False
    schema_type = schema.get("type")
    if schema_type == "null" or (isinstance(schema_type, list) and "null" in schema_type):
        return True
    if schema.get("nullable") is True:
        return True
    return any(isinstance(variants := schema.get(union_key), list)
               and any(isinstance(v, dict) and v.get("type") == "null" for v in variants)
               for union_key in ("anyOf", "oneOf"))


def _coerce_json(value: str, expected_python_type: type):
    """json.loads *value* when the schema expects array/object; original string on mismatch."""
    name = expected_python_type.__name__
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError) as exc:
        logger.warning("coerce_tool_args: failed to parse string as JSON for expected type %s: %s", name, exc)
        return value
    if isinstance(parsed, expected_python_type):
        logger.debug("coerce_tool_args: coerced string to %s via json.loads", name)
        return parsed
    logger.warning("coerce_tool_args: JSON-parsed value is %s, expected %s — skipping coercion",
                   type(parsed).__name__, name)
    return value


def _coerce_number(value: str, integer_only: bool = False):
    """Parse *value* as a number; original string on failure, inf/nan, or decimals when integer_only.

    Integer literals are parsed with ``int`` directly so large integers (Discord
    snowflakes, Telegram ids) keep full precision: a ``float`` round-trip silently
    corrupts values beyond 2**53. This guards integer branches newly coerced through
    type-less unions (#123345) and also fixes the pre-existing precision loss for a
    plain ``type: integer`` (which already corrupted large ids on main). The set of
    accepted strings is unchanged — ``float`` already accepted underscores and
    unicode digits.
    """
    try:
        return int(value.strip())
    except (ValueError, OverflowError):
        pass
    try:
        f = float(value)
    except (ValueError, OverflowError):
        return value
    if f != f or f in (float("inf"), float("-inf")):
        return value  # not JSON-serializable
    if f == int(f):
        # The float may have rounded ("9007199254740993e0") or underflowed ("1e-500") onto an
        # integer: return an int only when the literal itself is that exact integer.
        exact = _exact_integer(value)
        if exact is not None:
            return exact
    return value if integer_only else f


def _exact_integer(value: str) -> int | None:
    """The integer *value* spells exactly (``"1e3"``, ``"2.0"``), or ``None`` when it is not one."""
    try:
        d = Decimal(value.strip())
    except InvalidOperation:
        return None
    return int(d) if d.is_finite() and d == d.to_integral_value() else None


def _coerce_boolean(value: str):
    """Parse "true"/"false" (case-insensitive); original string otherwise."""
    return {"true": True, "false": False}.get(value.strip().lower(), value)


# JSON-Schema scalar/container type -> coercer; "null" and unions are handled in _coerce_value.
_SCALAR_COERCERS = {
    "integer": lambda v: _coerce_number(v, integer_only=True),
    "number": _coerce_number,
    "boolean": _coerce_boolean,
    "array": lambda v: _coerce_json(v, list),
    "object": lambda v: _coerce_json(v, dict),
}


# =========================================================================
# [CN-fork P-013] Tool argument KEY repair (alias tables + fuzzy fallback)
# [CN-fork P-104] Peel ``{"arguments": {...}}`` wrappers
#
# Upstream v0.23.6 moved the call path to tools/calls.py and argument repair here;
# the fork's model_tools.py versions are ported as-is (rapidfuzz -> difflib per
# D-0038). ``tools.calls.handle_function_call`` runs ``unwrap_nested_arguments``
# before coercion and ``repair_tool_arg_keys`` after the request-middleware seam.
# model_tools re-exports these names for back-compat (tests, plugins).
# =========================================================================

_TOOL_FIELD_ALIASES_GENERAL = {
    "operation": "action",
    "op": "action",
    "instruction": "prompt",
    "task": "prompt",
    "request": "prompt",
    "objective": "goal",
    "options": "choices",
    "answers": "choices",
    "n": "limit",
    "max": "limit",
    "max_results": "limit",
    "top_n": "limit",
    "num": "limit",
    "skip": "offset",
    "lines": "limit",
    "title": "name",
}

_TOOL_FIELD_ALIASES_FILE = {
    "file": "path",
    "filepath": "path",
    "file_path": "path",
    "filename": "path",
    "file_name": "path",
    "dir": "path",
    "directory": "path",
    "folder": "path",
    "location": "path",
    "body": "content",
    "source": "content",
    "value": "content",
    "write_mode": "mode",
    "out": "output_path",
    "output": "output_path",
    "destination": "output_path",
    "dest": "output_path",
    "paths": "file_path",
    "file_list": "file_path",
    "filter": "file_glob",
    "file_pattern": "file_glob",
    "glob": "file_glob",
    "regex": "pattern",
    "expr": "pattern",
    "expression": "pattern",
    "match": "pattern",
    "original": "old_string",
    "old_str": "old_string",
    "old_content": "old_string",
    "replace_with": "new_string",
    "new_str": "new_string",
    "new_content": "new_string",
    "replacement": "new_string",
    "all": "replace_all",
    "cross_profile_guard": "cross_profile",
}

_TOOL_FIELD_ALIASES_SHELL = {
    "cmd": "command",
    "script": "command",
    "shell_command": "command",
    "program": "code",
    "snippet": "code",
    "python": "code",
    "wait": "timeout",
    "delay": "timeout",
    "time_limit": "timeout",
    "duration": "timeout",
    "bg": "background",
    "async": "background",
    "detach": "background",
    "arguments": "acp_args",
    "params": "acp_args",
    "arg": "acp_args",
    "parameters": "acp_args",
    "working_dir": "workdir",
    "work_dir": "workdir",
    "cwd": "workdir",
    "interactive": "pty",
    "terminal_mode": "pty",
    "notify": "notify_on_complete",
    "patterns": "watch_patterns",
    "watch": "watch_patterns",
    "stdin": "data",
    "process_id": "session_id",
    "pid": "session_id",
}

_TOOL_FIELD_ALIASES_WEB = {
    "link": "image_url",
    "href": "image_url",
    "address": "image_url",
    "uri": "image_url",
    "site": "image_url",
    "image": "image_url",
    "img": "image_url",
    "src": "image_url",
    "photo": "image_url",
    "picture": "image_url",
    "q": "query",
    "keyword": "query",
    "keywords": "query",
    "term": "query",
    "search": "query",
    "query": "question",
}

_TOOL_FIELD_ALIASES_TASK = {
    "tools": "toolsets",
    "jobs": "tasks",
    "batch": "tasks",
    "background": "context",
    "instructions": "goal",
    "role_type": "role",
    "command": "acp_command",
    "args": "acp_args",
}

_TOOL_FIELD_ALIASES_TODO = {
    "items": "todos",
    "list": "todos",
    "tasks": "todos",
    "entries": "todos",
    "update": "merge",
}

_TOOL_FIELD_ALIASES_INPUT = {
    "input": "text",
}

_TOOL_FIELD_ALIASES_SEARCH = {
    "search_type": "target",
    "format": "output_mode",
    "order": "sort",
    "message_id": "around_message_id",
    "around": "around_message_id",
    "msg_id": "around_message_id",
    "window_size": "window",
    "roles": "role_filter",
    "context_lines": "context",
    "queries": "question",
}

_TOOL_FIELD_ALIASES_MEMORY = {
    "old": "old_text",
    "previous": "old_text",
}

_TOOL_FIELD_ALIASES_CRONJOB = {
    "cron": "schedule",
    "repeat_count": "repeat",
    "delivery": "deliver",
    "disable_agent": "no_agent",
    "without_agent": "no_agent",
    "toolsets": "enabled_toolsets",
    "profile_name": "profile",
}

_TOOL_FIELD_ALIASES_SKILL = {
    "type": "category",
    "group": "category",
    "tag": "category",
    "umbrella": "absorbed_into",
    "merge_into": "absorbed_into",
}
TOOL_FIELD_ALIASES = {
    **_TOOL_FIELD_ALIASES_GENERAL,
    **_TOOL_FIELD_ALIASES_FILE,
    **_TOOL_FIELD_ALIASES_SHELL,
    **_TOOL_FIELD_ALIASES_WEB,
    **_TOOL_FIELD_ALIASES_TASK,
    **_TOOL_FIELD_ALIASES_TODO,
    **_TOOL_FIELD_ALIASES_INPUT,
    **_TOOL_FIELD_ALIASES_SEARCH,
    **_TOOL_FIELD_ALIASES_MEMORY,
    **_TOOL_FIELD_ALIASES_CRONJOB,
    **_TOOL_FIELD_ALIASES_SKILL,
}

# Per-tool alias overrides that take precedence over the global
# TOOL_FIELD_ALIASES.  Use this when a tool has argument names that
# conflict with global aliases (e.g. ``delegate_task`` uses ``goal``
# instead of ``prompt``, or ``cronjob`` uses ``action`` instead of
# ``acp_command``).
TOOL_SPECIFIC_ALIASES: dict[str, dict[str, str]] = {
    # delegate_task uses 'goal' rather than 'prompt'; redirect LLM
    # synonyms that would otherwise map to the wrong field globally.
    "delegate_task": {
        "task": "goal",
        "prompt": "goal",
        "description": "goal",
    },
    # cronjob has unique arg names that shouldn't be globally aliased.
    "cronjob": {
        "command": "action",
        "background": "no_agent",
        "message": "prompt",
    },
    # process: a kimi-style boolean `wait` means "block" (action='poll' +
    # block=true == action='wait'). The global alias would map it to the
    # integer `timeout`, which is wrong for the process tool.
    "process": {
        "wait": "block",
    },
}

# Optional callback for notifying external systems (TUI, ACP) about argument repairs.
# Signature: (tool_name: str, original_keys: list, repaired_keys: list) -> None
_arg_repair_callback: Optional[Callable[[str, list, list], None]] = None


def set_arg_repair_callback(callback: Optional[Callable[[str, list, list], None]]) -> None:
    """Register a callback notified when tool argument keys are repaired (top-level keys only)."""
    global _arg_repair_callback
    _arg_repair_callback = callback


def get_arg_repair_callback() -> Optional[Callable]:
    """Return the currently registered argument repair callback."""
    return _arg_repair_callback


def repair_tool_arg_keys(
    tool_name: str,
    args: dict[str, Any],
    _recursive: bool = False,
    _properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Repair tool call argument keys to match the tool's JSON Schema.

    LLMs frequently use alternative field names (e.g. "file" instead of
    "path", "text" instead of "title").  This function maps common aliases,
    applies per-tool overrides (see ``TOOL_SPECIFIC_ALIASES``), and falls
    back to fuzzy matching so the call succeeds instead of failing with
    "unknown parameter".

    Per-tool aliases are checked first and take precedence over global
    aliases when they disagree.

    Runs *before* ``coerce_tool_args()`` so repaired keys then have their
    values coerced as usual.
    """
    if not args or not isinstance(args, dict):
        return args

    if _recursive:
        properties = _properties
    else:
        schema = registry.get_schema(tool_name)
        if not schema:
            return args
        properties = (schema.get("parameters") or {}).get("properties")

    if not properties:
        return args

    expected = set(properties.keys())
    if not expected:
        return args
    # Keys the registry accepts outside the static schema (``compat_args``, e.g. patch's V4A
    # ``mode``/``patch``) are valid as sent: never alias or fuzzy-rename them.
    compat: frozenset = frozenset()
    if not _recursive:
        compat = frozenset(getattr(registry.get_entry(tool_name), "compat_args", None) or ())

    # Build a set of keys that are already correct (exact match).
    already_ok = set(args.keys()) & expected
    missing = expected - already_ok

    # For top-level calls, check whether the schema contains nested
    # objects or arrays of objects that might need recursive repair.
    has_nested_schema = False
    if not _recursive:
        has_nested_schema = any(
            (
                p.get("type") == "object" and "properties" in p
            )
            or (
                p.get("type") == "array"
                and isinstance(p.get("items"), dict)
                and p["items"].get("type") == "object"
                and "properties" in p["items"]
            )
            for p in properties.values()
        )

    if not missing and not has_nested_schema:
        return args

    # Try alias mapping for missing fields.
    # Per-tool aliases take precedence over global aliases.
    repaired = dict(args)
    used_aliases: set[str] = set()
    tool_aliases = TOOL_SPECIFIC_ALIASES.get(tool_name, {})

    for bad_key in list(repaired.keys()):
        if bad_key in expected or bad_key in compat:
            continue
        canonical = tool_aliases.get(bad_key) or TOOL_FIELD_ALIASES.get(bad_key)
        if canonical and canonical in missing:
            repaired[canonical] = repaired.pop(bad_key)
            missing.discard(canonical)
            used_aliases.add(bad_key)

    # Fuzzy match remaining missing fields against still-unmapped keys.
    remaining_bad = [k for k in repaired if k not in expected and k not in compat]
    if remaining_bad and missing:
        import difflib
        candidates: list[tuple[float, str, str]] = []
        for miss in missing:
            if len(miss) < 4:
                continue
            cutoff = 0.75 if len(miss) >= 8 else 0.80
            close = difflib.get_close_matches(miss, remaining_bad, n=1, cutoff=cutoff)
            if close:
                matched = close[0]
                if len(matched) < 4:
                    continue
                ratio = difflib.SequenceMatcher(None, miss, matched).ratio()
                candidates.append((ratio, miss, matched))

        candidates.sort(key=lambda x: x[0], reverse=True)
        used_fuzzy: set[str] = set()
        for _ratio, miss, matched in candidates:
            if matched in used_fuzzy:
                continue
            used_fuzzy.add(matched)
            repaired[miss] = repaired.pop(matched)

    if not _recursive:
        _repair_nested_args(tool_name, repaired, properties)

    return repaired


def _repair_nested_args(
    tool_name: str,
    args: dict[str, Any],
    schema_properties: dict[str, Any],
) -> dict[str, Any]:
    """Recursively repair field names inside nested dicts and lists of dicts.

    Walks through *args* using *schema_properties* to decide when a value
    should be treated as a nested object or an array of objects, then
    calls :func:`repair_tool_arg_keys` on each nested dict.
    """
    if not isinstance(args, dict) or not schema_properties:
        return args

    for key, value in list(args.items()):
        prop_schema = schema_properties.get(key)
        if not prop_schema:
            continue

        # Nested object with its own properties.
        if (
            isinstance(value, dict)
            and prop_schema.get("type") == "object"
            and "properties" in prop_schema
        ):
            inner_props = prop_schema["properties"]
            args[key] = repair_tool_arg_keys(
                tool_name, value, _recursive=True, _properties=inner_props
            )
            _repair_nested_args(tool_name, args[key], inner_props)

        # Array of objects with properties.
        elif isinstance(value, list) and prop_schema.get("type") == "array":
            items_schema = prop_schema.get("items", {})
            if (
                isinstance(items_schema, dict)
                and items_schema.get("type") == "object"
                and "properties" in items_schema
            ):
                inner_props = items_schema["properties"]
                new_list: list[Any] = []
                for item in value:
                    if isinstance(item, dict):
                        repaired_item = repair_tool_arg_keys(
                            tool_name, item, _recursive=True, _properties=inner_props
                        )
                        _repair_nested_args(tool_name, repaired_item, inner_props)
                        new_list.append(repaired_item)
                    else:
                        new_list.append(item)
                args[key] = new_list

    return args


def repair_tool_arg_keys_and_notify(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """``repair_tool_arg_keys`` + log + repair callback; never raises."""
    try:
        repaired = repair_tool_arg_keys(tool_name, args)
    except Exception:  # never break dispatch over a repair attempt
        logger.debug("repair_tool_arg_keys failed for %s", tool_name, exc_info=True)
        return args
    if isinstance(repaired, dict) and isinstance(args, dict) and repaired != args:
        logger.info("Repaired tool argument keys for %s: %s -> %s",
                    tool_name, list(args.keys()), list(repaired.keys()))
        if _arg_repair_callback is not None:
            try:
                _arg_repair_callback(tool_name, list(args.keys()), list(repaired.keys()))
            except Exception:
                pass  # Never let callback failure break tool dispatch
    return repaired


_MAX_NESTED_ARGUMENT_LAYERS = 8


def unwrap_nested_arguments(args: Any, schema: Optional[dict]) -> Any:
    """Peel ``{"arguments": {...}}`` wrappers a model added around real args.

    CN fork (P-104, Desktop #554): some models wrap a tool call's parameters
    in one or more ``arguments`` layers (``{"arguments": {"arguments":
    {"command": "ls"}}}``), so every required field resolved to ``None`` and
    the tool failed on each retry. When the tool's schema does not itself
    declare an ``arguments`` parameter and the payload's only key is
    ``arguments`` holding an object (or a JSON object string), use the inner
    object instead. Anything else is returned unchanged.
    """
    if not isinstance(args, dict) or not schema:
        return args
    properties = (schema.get("parameters") or {}).get("properties") or {}
    if "arguments" in properties:
        return args
    for _ in range(_MAX_NESTED_ARGUMENT_LAYERS):
        if len(args) != 1 or "arguments" not in args:
            break
        inner = args["arguments"]
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except (ValueError, TypeError):
                break
        if not isinstance(inner, dict):
            break
        args = inner
    return args
