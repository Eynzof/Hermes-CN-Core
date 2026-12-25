"""Tool tier policy: first-class (always eager) vs second-class (deferred behind
tool_search). Pure policy + classification helpers, no I/O beyond the registry lookup.

Resolution order for one registered tool (see plan §3.3):
  bridge names        -> "bridge"       (never deferrable, never catalogued)
  defer list          -> "second_class" (always wins over an explicit first_class)
  ToolEntry.first_class (True/False)    -> the tool author's explicit declaration
  config first_class  -> explicit list replaces the default whitelist wholesale
  default             -> FIRST_CLASS_TOOL_NAMES; every other registered/core tool is
                         second-class. Tools we cannot classify stay visible (never
                         silently dropped: the OpenClaw #84141 regression guard).

Legacy compatibility: a user `tools.tool_search.defer` list without an explicit
`first_class` keeps the pre-P-076 semantics (core + session-gated GUI surfaces eager,
defer list + MCP/plugin deferred).
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from toolsets import CLIENT_SURFACE_TOOLSETS, TOOLSET_SESSION_PLATFORMS

# Central default first-class whitelist. Mirrors DEFAULT_CONFIG["tools"]["tool_search"]
# ["first_class"] (config_defaults is a pure-data leaf and cannot import this module);
# tests/tools/test_tool_first_class.py pins the relationship.
FIRST_CLASS_TOOL_NAMES = (
    "terminal", "read_file", "write_file", "patch", "search_files", "clarify",
    "execute_code", "delegate_task", "skill_view",
)

# Session-gated GUI toolsets: only relevant in legacy mode (and for out_of_scope_reason).
DIRECT_SURFACE_TOOLSETS = CLIENT_SURFACE_TOOLSETS | frozenset(TOOLSET_SESSION_PLATFORMS.keys())

_BRIDGE_NAMES = frozenset({"tool_search", "tool_describe", "tool_call"})


def default_first_class_names() -> frozenset[str]:
    """The central default whitelist (DEFAULT_CONFIG wins so config discovery/runtime agree)."""
    try:
        from hermes_cli.config_defaults import DEFAULT_CONFIG
        configured = DEFAULT_CONFIG["tools"]["tool_search"].get("first_class")
        if isinstance(configured, (list, tuple, set)):
            return frozenset(str(n).strip() for n in configured if str(n).strip())
    except Exception:  # health: allow BLE001, S110 -- a missing defaults module keeps the pinned tuple
        pass
    return frozenset(FIRST_CLASS_TOOL_NAMES)


def core_tool_names() -> frozenset[str]:
    """``toolsets._HERMES_CORE_TOOLS`` (lazy: toolsets imports tools.registry)."""
    try:
        from toolsets import _HERMES_CORE_TOOLS
        return frozenset(_HERMES_CORE_TOOLS)
    except Exception:  # health: allow BLE001 -- an unavailable toolsets module reads as no core names
        return frozenset()


def _registry_entry(name: str) -> Any:
    try:
        from tools.registry import registry
        return registry.get_entry(name)
    except Exception:  # health: allow BLE001 -- an unregistered name has no entry
        return None


def _registry_toolset(name: str) -> Optional[str]:
    toolset = getattr(_registry_entry(name), "toolset", None)
    return toolset if isinstance(toolset, str) else None


def _declared_first_class(name: str) -> Optional[bool]:
    """ToolEntry.first_class: None = undecided, True/False = explicit author declaration."""
    declared = getattr(_registry_entry(name), "first_class", None)
    return declared if isinstance(declared, bool) else None


def _config_parts(config: Any) -> tuple[Optional[frozenset], Optional[frozenset], bool]:
    """(first_class_tools, defer_tools, legacy_defer_mode) from a ToolSearchConfig, a
    legacy defer-name set/list, or None (new defaults)."""
    if config is None:
        return None, None, False
    if isinstance(config, (set, frozenset, list, tuple)):
        return None, frozenset(str(n) for n in config), True
    first = getattr(config, "first_class_tools", None)
    defer = getattr(config, "defer_tools", None)
    legacy = getattr(config, "legacy_defer_mode", None)
    if legacy is None:
        legacy = defer is not None and first is None
    return first, defer, bool(legacy)


def _is_known_tool(name: str) -> bool:
    """Registered now, or a static core tool (even before discovery)."""
    return name in core_tool_names() or _registry_entry(name) is not None


def exposure_for_tool(name: str, config: Any = None) -> Optional[str]:
    """Exposure override for one tool (exact tool name > source/toolset key), or None."""
    exposure = getattr(config, "exposure", None)
    if not isinstance(exposure, dict) or not exposure:
        return None
    if name in exposure:
        return exposure[name]
    toolset = _registry_toolset(name)
    if toolset:
        if toolset in exposure:
            return exposure[toolset]
        if toolset.startswith("mcp-") and toolset[4:] in exposure:
            return exposure[toolset[4:]]
    return None


def classify_tool_name(name: str, config: Any = None) -> str:
    """Return ``"bridge" | "first_class" | "second_class" | "hidden"`` for one tool name."""
    if not name or name in _BRIDGE_NAMES:
        return "bridge"
    hidden = getattr(config, "hidden", None)
    if hidden and name in hidden:
        return "hidden"
    exposure = exposure_for_tool(name, config)
    if exposure == "hidden":
        return "hidden"
    if exposure == "direct":
        return "first_class"
    if exposure in ("deferred", "codemode"):
        return "second_class"
    always_load = getattr(config, "always_load", None)
    if always_load and name in always_load:
        return "first_class"
    first, defer, legacy = _config_parts(config)
    if defer is not None and name in defer:
        return "second_class"
    declared = _declared_first_class(name)
    if first is not None:
        # An explicit user list replaces the default whitelist wholesale.
        if name in first:
            return "first_class"
        if not _is_known_tool(name):
            return "first_class"
        return "second_class"
    if legacy:
        if declared is not None:
            return "first_class" if declared else "second_class"
        if name in core_tool_names():
            return "first_class"
        toolset = _registry_toolset(name)
        if toolset is not None and (toolset.startswith("mcp-") or toolset not in DIRECT_SURFACE_TOOLSETS):
            return "second_class"
        return "first_class"
    if declared is not None:
        return "first_class" if declared else "second_class"
    if name in default_first_class_names():
        return "first_class"
    if not _is_known_tool(name):
        return "first_class"
    return "second_class"


def is_deferrable_tool_name(name: str, config: Any = None) -> bool:
    """True when *name* is second-class (deferred behind tool_search) under *config*.

    ``config`` may be a ``ToolSearchConfig``, a legacy set/list of defer names
    (kept for callers/tests from the old signature), or None for the new defaults."""
    return classify_tool_name(name, config) == "second_class"


def is_first_class_tool_name(name: str, config: Any = None) -> bool:
    """True when *name* is first-class (always present in tools[]) under *config*."""
    return classify_tool_name(name, config) == "first_class"


def is_bridge_tool(name: str) -> bool:
    return name in _BRIDGE_NAMES


def classify_tools(tool_defs: Iterable[dict[str, Any]], config: Any = None,
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a tool-defs list into (first_class/visible, second_class/deferrable);
    bridge tools are dropped (re-added after classification)."""
    from tools.tool_search_catalog import _fn

    visible: list[dict[str, Any]] = []
    deferrable: list[dict[str, Any]] = []
    for td in tool_defs:
        name = _fn(td).get("name", "")
        tier = classify_tool_name(name, config)
        if tier in ("bridge", "hidden"):
            continue
        (deferrable if tier == "second_class" else visible).append(td)
    return visible, deferrable


__all__ = [
    "DIRECT_SURFACE_TOOLSETS",
    "FIRST_CLASS_TOOL_NAMES",
    "classify_tool_name",
    "classify_tools",
    "core_tool_names",
    "default_first_class_names",
    "exposure_for_tool",
    "is_bridge_tool",
    "is_deferrable_tool_name",
    "is_first_class_tool_name",
]
