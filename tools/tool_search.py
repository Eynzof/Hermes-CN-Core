"""Progressive tool disclosure ("tool search"): second-class tools are replaced in the
model-visible array by three bridge tools — tool_search / tool_describe / tool_call.
Invariants: first-class tools (the central whitelist, ToolEntry.first_class declarations
and config overrides — see tools/tool_search_policy.py) are sent with full schemas and
never defer; every other registered tool (remaining core tools, MCP, plugins, in-scope
GUI tools) is second-class; ANY second-class tool activates the bridge (the listing
scales with budget, not activation); the catalog is stateless — rebuilt from the live
tool-defs every assembly (a session-keyed one drifts and silently drops tools); bridge
calls route through ``model_tools.handle_function_call``; a second-class name is not
callable until tool_search/tool_describe has mentioned it in this session
(agent/tool_search_activation.py)."""

from __future__ import annotations

import functools
import orjson
import logging
import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from hermes_cli.config_defaults import DEFAULT_CONFIG
from tools.registry import tool_error
from tools.tool_search_policy import (
    DIRECT_SURFACE_TOOLSETS as _DIRECT_SURFACE_TOOLSETS,
    classify_tool_name as _policy_classify_tool_name,
    classify_tools as _policy_classify_tools,
    core_tool_names as _core_tool_names,
    default_first_class_names,
    exposure_for_tool,
    is_bridge_tool,
    is_deferrable_tool_name,
)
from tools.tool_search_catalog import (
    BRIDGE_TOOL_NAMES, CHARS_PER_TOKEN, TOOL_CALL_NAME, TOOL_DESCRIBE_NAME, TOOL_SEARCH_NAME,
    CatalogEntry, _fn, _listing_group_label, _registry_entry, _registry_toolset,
    build_catalog, build_catalog_listing_with_form, build_compact_catalog_listing,
    find_exact_entry, search_catalog)
from tools.tool_search_validation import (
    local_batch_error, normalize_tool_call_entries, not_deferrable_error, session_unavailable_error,
    unavailable_in_session_reason, validate_deferred_call_args)
from tools.connectors import CONNECTOR_BATCH_SENTINEL, is_connector_name
from tools.connectors.search import (
    connections_in_scope, connector_entries_by_group, connectors_unavailable, remote_schemas_for)
import json

logger = logging.getLogger("tools.tool_search")
# Bound the work one bridge call requests. Search is capped at the gateway's
# own limit: the connector search route answers 7 use_cases per request and
# returns HTTP 502 for 8 or more (measured 2026-09-09), and one local call
# maps to one gateway request. Describe has no such remote limit.
_MAX_QUERIES_PER_CALL = 7
_MAX_DESCRIBE_NAMES_PER_CALL = 10


@dataclass(frozen=True)
class ToolSearchConfig:
    """Resolved, validated tool-search configuration for a single assembly."""
    enabled: str  # "auto" (budget-gated default) | "on" (always defer) | "off"
    # Listing budget as % of context; does NOT gate activation, only bounds how much
    # the embedded manifest may consume before it degrades (full -> names -> bare).
    threshold_pct: float  # 0..100
    search_default_limit: int
    max_search_limit: int
    listing: str = "auto"  # "auto"/"on" = embed the manifest when it fits; "off" = bare bridge
    listing_max_tokens: int = 2000  # budget = min(this, threshold_pct% of context)
    # One-shot sessions (-z/-q) get a compact names-only listing and a tool_search+tool_call
    # bridge by default; true drops the bridge entirely (visible/first-class tools only).
    oneshot_disable_bridge: bool = False
    # Budget gate for enabled="auto": defer once the second-class set exceeds either leg
    # (count > defer_max_tools, or estimated tokens > min(defer_max_tokens, ctx*ratio)).
    defer_max_tools: int = 64
    defer_max_tokens: int = 27_500
    auto_context_ratio: float = 0.15
    # None = default policy; explicit lists replace their respective defaults wholesale.
    defer_tools: Optional[frozenset] = None
    first_class_tools: Optional[frozenset] = None
    # Gate: a second-class tool must be activated by tool_search/tool_describe first.
    require_search_first: bool = True
    # Surface-wide budget: applies to the WHOLE tools[] array, not just deferrable tools.
    surface_budget_tokens: int = 10_000
    surface_context_ratio: float = 0.10
    # Per-source / per-tool exposure overrides: direct | deferred | codemode | hidden.
    exposure: dict[str, str] = field(default_factory=dict)
    always_load: frozenset = frozenset()
    hidden: frozenset = frozenset()
    ptc_mode: str = "off"

    @property
    def legacy_defer_mode(self) -> bool:
        """Explicit user ``defer`` without an explicit ``first_class`` = pre-P-076 behavior."""
        return self.defer_tools is not None and self.first_class_tools is None

    @property
    def effective_defer_tools(self) -> frozenset:
        return self.defer_tools if self.defer_tools is not None else frozenset()

    @property
    def effective_first_class_tools(self) -> frozenset:
        """First-class names for display/tests; policy handles legacy mode specially."""
        defer = self.effective_defer_tools
        if self.first_class_tools is not None:
            return self.first_class_tools - defer
        if self.legacy_defer_mode:
            return _core_tool_names() - defer
        return default_first_class_names() - defer

    @classmethod
    def from_raw(cls, raw: Any, *, explicit_keys: Optional[set[str]] = None) -> ToolSearchConfig:
        """Build from a raw dict / legacy bool / None; every field is clamped and unknown
        values fall back to safe defaults — a config typo must not break the agent.

        ``explicit_keys`` names the keys the user's own config file wrote (see
        ``hermes_cli.config.read_raw_config_readonly``): ``load_config()`` always merges
        DEFAULT_CONFIG, so only explicit keys decide new-default vs legacy-defer mode."""
        if not isinstance(raw, dict):  # legacy bool / None
            raw = {"enabled": "off" if raw is False else "auto"}
        keys = set(raw.keys()) if explicit_keys is None else set(explicit_keys)
        max_search_limit = _clamped_int(raw.get("max_search_limit"), 25, 1, 50)

        def _name_list(key: str, *, example: str, fallback_desc: str) -> Optional[frozenset]:
            if key not in keys:
                return None
            value = raw.get(key)
            if value is None:
                return None
            if not isinstance(value, (list, tuple, set)):
                logger.warning(
                    "tools.tool_search.%s is %r, expected a YAML list of tool names (%s) - "
                    "using the %s.", key, value, example, fallback_desc)
                return None
            return frozenset(str(n).strip() for n in value if str(n).strip())

        defer_tools = _name_list(
            "defer", example="e.g. [todo_list, computer_use]; [] keeps every core tool eager",
            fallback_desc="default set")
        first_class_tools = _name_list(
            "first_class", example="e.g. [terminal, read_file, web_search]",
            fallback_desc="default first-class whitelist")
        if first_class_tools is not None and defer_tools:
            overlap = sorted(first_class_tools & defer_tools)
            if overlap:
                logger.warning(
                    "tools.tool_search: %s listed in both first_class and defer; defer wins.",
                    ", ".join(overlap))
        always_load = _name_list(
            "always_load", example="e.g. [delegate_task]", fallback_desc="empty pin list") or frozenset()
        hidden = _name_list(
            "hidden", example="e.g. [cronjob_manage]", fallback_desc="empty hidden list") or frozenset()
        exposure: dict[str, str] = {}
        raw_exposure = raw.get("exposure")
        if isinstance(raw_exposure, dict):
            for key, value in raw_exposure.items():
                mode = str(value or "").strip().lower()
                if mode in ("direct", "deferred", "codemode", "hidden"):
                    exposure[str(key).strip()] = mode
                elif str(key).strip():
                    logger.warning(
                        "tools.tool_search.exposure[%r] is %r; expected direct|deferred|codemode|hidden - ignored.",
                        key, value)
        return cls(
            enabled=_tri_state(raw.get("enabled", "auto")),
            threshold_pct=max(0.0, min(100.0, _safe_float(raw.get("threshold_pct"), 5.0))),
            search_default_limit=_clamped_int(
                raw.get("search_default_limit"), 5, 1, max_search_limit),
            max_search_limit=max_search_limit,
            listing=_tri_state(raw.get("listing", "auto")),
            listing_max_tokens=_clamped_int(raw.get("listing_max_tokens"), 2000, 200, 60000),
            oneshot_disable_bridge=_bool_setting(raw.get("oneshot_disable_bridge", False)),
            defer_max_tools=_clamped_int(raw.get("defer_max_tools"), 64, 0, 10000),
            defer_max_tokens=_clamped_int(raw.get("defer_max_tokens"), 27_500, 200, 200_000),
            auto_context_ratio=max(0.0, min(1.0, _safe_float(raw.get("auto_context_ratio"), 0.15))),
            defer_tools=defer_tools,
            first_class_tools=first_class_tools,
            require_search_first=_bool_setting(raw.get("require_search_first", True)),
            surface_budget_tokens=_clamped_int(raw.get("surface_budget_tokens"), 10_000, 0, 1_000_000),
            surface_context_ratio=max(0.0, min(1.0, _safe_float(raw.get("surface_context_ratio"), 0.10))),
            exposure=exposure,
            always_load=always_load,
            hidden=hidden,
            ptc_mode=str(raw.get("ptc_mode", "off")).strip().lower() if str(raw.get("ptc_mode", "off")).strip().lower() in ("on", "off") else "off",
        )


_TRI_STATE_ALIASES = {"true": "on", "1": "on", "yes": "on", "false": "off", "0": "off", "no": "off"}
_FALSE_STRINGS = {"false", "0", "no", "off", "none", ""}


def _bool_setting(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    return bool(value)


def _tri_state(value: Any) -> str:
    """Normalize an ``auto``/``on``/``off`` setting (bool-ish aliases accepted)."""
    text = str(value).strip().lower()
    return _TRI_STATE_ALIASES.get(text, text if text in ("auto", "on", "off") else "auto")


def _clamped_int(value: Any, fallback: int, lo: int, hi: int) -> int:
    """``int(value)`` (or ``fallback`` when unparseable) clamped to ``[lo, hi]``."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = fallback
    return max(lo, min(hi, value))


def _safe_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _explicit_config_keys(_cfg_mod: Any, merged_ts: Any) -> Optional[set[str]]:
    """Keys the user's config.yaml actually wrote for tools.tool_search.

    ``load_config()`` merges DEFAULT_CONFIG (which now carries first_class + defer), so
    presence in the merged dict cannot tell an operator's explicit ``defer`` (legacy mode)
    from the default. Raw-config keys do; a merged value that differs from DEFAULT_CONFIG
    also counts (test/loader overrides). Fail-open to None = treat present keys explicit."""
    try:
        raw = _cfg_mod.read_raw_config_readonly() or {}
        raw_tools = raw.get("tools") if isinstance(raw, dict) else None
        raw_ts = raw_tools.get("tool_search") if isinstance(raw_tools, dict) else None
        explicit: set[str] = set(raw_ts.keys()) if isinstance(raw_ts, dict) else set()
    except Exception:  # health: allow BLE001 -- raw-config read failed; callers treat None as keys unknown
        return None
    if isinstance(merged_ts, dict):
        default_ts = DEFAULT_CONFIG["tools"]["tool_search"]
        explicit |= {k for k in ("defer", "first_class")
                     if k in merged_ts and merged_ts.get(k) != default_ts.get(k)}
    return explicit


def _config_from_loader(loader_name: str) -> ToolSearchConfig:
    """Tool-search config via ``hermes_cli.config.<loader_name>`` (defaults on any failure)."""
    try:
        import hermes_cli.config as _cfg_mod
        tools_cfg = (getattr(_cfg_mod, loader_name)() or {}).get("tools")
        tools_cfg = tools_cfg if isinstance(tools_cfg, dict) else {}
        merged_ts = tools_cfg.get("tool_search")
        explicit = _explicit_config_keys(_cfg_mod, merged_ts)
        return ToolSearchConfig.from_raw(merged_ts, explicit_keys=explicit)
    except Exception as e:
        logger.debug("Failed to load tool-search config: %s", e)
        return ToolSearchConfig.from_raw(None, explicit_keys=set())


load_config = functools.partial(_config_from_loader, "load_config")
load_config_readonly = functools.partial(_config_from_loader, "load_config_readonly")  # no copy

# Kept for callers/tests of the pre-P-076 names (the policy module owns classification).
_DEFAULT_DEFERRED_TOOLS = frozenset(DEFAULT_CONFIG["tools"]["tool_search"]["defer"])


def _tool_def_names(tool_defs: Iterable[dict[str, Any]]) -> Iterable[str]:
    """Function names of a tool-defs list (``""`` for a nameless def)."""
    return (_fn(td).get("name", "") for td in tool_defs)


def session_tool_names(tool_defs: Iterable[dict[str, Any]]) -> frozenset[str]:
    """Every tool name in the session's ``tool_defs`` — what this session can actually
    reach. Public wrapper over the private name extractor so callers outside this module
    (the ``model_tools`` dispatcher) can scope error messages to the real session."""
    return frozenset(n for n in _tool_def_names(tool_defs) if n)


def classify_tools(tool_defs: list[dict[str, Any]], config: Any = None,
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a tool-defs list into (first-class/visible, second-class/deferrable) under
    *config* (ToolSearchConfig, legacy defer-name set, or None); bridge tools are dropped
    (re-added after classification)."""
    return _policy_classify_tools(tool_defs, config)


def _deferrable_in(tool_defs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Second-class subset of pre-assembly ``tool_defs`` under the read-only user config."""
    return classify_tools(tool_defs, load_config_readonly())[1]


def is_hidden_tool_name(name: str, config: Any = None) -> bool:
    """True when *name* is hidden by config (hidden list or exposure: hidden)."""
    if not name:
        return False
    cfg = config if config is not None else load_config_readonly()
    if name in (getattr(cfg, "hidden", None) or ()):
        return True
    return exposure_for_tool(name, cfg) == "hidden"


def hidden_tool_names(config: Any = None) -> frozenset[str]:
    """Every tool name hidden in this session (explicit list + hidden exposure sources)."""
    cfg = config if config is not None else load_config_readonly()
    names: set[str] = set(getattr(cfg, "hidden", None) or ())
    exposure = getattr(cfg, "exposure", None) or {}
    if any(mode == "hidden" for mode in exposure.values()):
        try:
            from tools.registry import registry
            for entry in registry.get_all_entries():
                if exposure_for_tool(entry.name, cfg) == "hidden":
                    names.add(entry.name)
        except Exception:  # health: allow BLE001, S110 -- the registry scan is best-effort; explicit hidden keys still apply
            pass
        for key, mode in exposure.items():
            if mode == "hidden":
                names.add(str(key))
    return frozenset(names)


def effective_surface_budget(config: Any, context_length: Optional[int]) -> int:
    """Whole-surface token cap: min(surface_budget_tokens, ratio × window); 0 = disabled."""
    cap = int(getattr(config, "surface_budget_tokens", 0) or 0)
    if cap <= 0:
        return 0
    ratio = float(getattr(config, "surface_context_ratio", 0.0) or 0.0)
    if isinstance(context_length, int) and not isinstance(context_length, bool) and context_length > 0:
        cap = min(cap, int(context_length * ratio))
    return max(0, cap)


def estimate_tokens_from_schemas(tool_defs: Iterable[dict[str, Any]]) -> int:
    """Token cost via the chars/4 rule (order-of-magnitude precision suffices)."""
    def _chars(td: dict[str, Any]) -> int:
        try:
            return len(orjson.dumps(td).decode('utf-8'))
        except (TypeError, ValueError):
            return len(str(td))
    return math.ceil(sum(map(_chars, tool_defs)) / CHARS_PER_TOKEN)


def should_activate(config: ToolSearchConfig, deferrable_tokens: int,
                    context_length: Optional[int], *, deferrable_count: int = 0,
                    connections_granted: bool = False, surface_tokens: int = 0) -> bool:
    """Whether the tool-search bridge replaces the deferrable tools.

    ``"off"`` never activates. Connected-app connectors always activate the bridge (connector
    search is its own path). ``"on"`` forces deferral whenever any deferrable tool exists (the
    pre-budget P-076 behavior). ``"auto"`` is the budget-gated default: defer only once the
    second-class set exceeds the count leg (``> defer_max_tools``), the second-class token leg
    (``> min(defer_max_tokens, context_length * auto_context_ratio)``), or the whole-surface leg
    (surface_tokens > min(surface_budget_tokens, context_length * surface_context_ratio)),
    so small toolsets stay eager and pay no search round trip."""
    if config.enabled == "off":
        return False
    if connections_granted:
        return True
    if deferrable_count <= 0 and deferrable_tokens <= 0:
        return False
    if config.enabled == "on":
        return True
    if config.defer_max_tools > 0 and deferrable_count > config.defer_max_tools:
        return True
    cap = config.defer_max_tokens
    if isinstance(context_length, int) and not isinstance(context_length, bool) and context_length > 0:
        cap = min(cap, int(context_length * config.auto_context_ratio))
    if deferrable_tokens > cap:
        return True
    surface_budget = effective_surface_budget(config, context_length)
    return surface_budget > 0 and surface_tokens > surface_budget


def listing_token_budget(config: ToolSearchConfig, context_length: Optional[int]) -> int:
    """``min(listing_max_tokens, threshold_pct% of context)``; unknown context uses a 10K
    percentage leg (5% of a typical 200K window)."""
    pct_leg = (int(context_length * (config.threshold_pct / 100.0))
               if context_length and context_length > 0 else 10_000)
    return max(0, min(config.listing_max_tokens, pct_leg))


def _bridge_schema(name: str, description: str, properties: dict[str, Any],
                   required: list[str]) -> dict[str, Any]:
    """One OpenAI-style function schema (key order is part of the frozen bytes)."""
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


_CONNECTIONS_HINT = (
    " Searches also cover the user's connected app accounts, whose tools are hosted and so "
    "never listed here (results named `connectors__<app>__<tool>`); `manage_connections` checks "
    "or connects an account and installs MCP servers.")


def _search_description(deferred_count: int, listing: Optional[str], listing_form: str,
                        connections_granted: bool = False, include_describe: bool = True) -> str:
    """tool_search bridge description with the listing embedded (framing per ``listing_form``).
    ``connections_granted`` adds the one sentence that ties ``connectors__`` names to
    ``manage_connections``; without that tool in the session the sentence would name a tool
    the model cannot call. ``include_describe=False`` (one-shot bridge) omits the
    ``tool_describe`` pointer, since ``names`` covers batch schema loading there."""
    head = (
        f"Search {deferred_count} additional tools loaded on demand. "
        if deferred_count else "Search remote connector tools. "
    )
    if include_describe:
        body = (
            "Use `exact_name` (one tool's full schema), `names` (several in batch), or keyword "
            "`queries` (one per capability). Matches are activated: call them directly by name "
            f"afterwards (or via `{TOOL_CALL_NAME}`); `{TOOL_DESCRIBE_NAME}` loads schemas in "
            "batch. Tools already in your list need no search."
        )
    else:
        body = (
            "Use `exact_name` (one tool's full schema), `names` (several in batch), or keyword "
            "`queries` (one per capability). Matches are activated — call them directly by name "
            f"afterwards (or via `{TOOL_CALL_NAME}`)."
        )
    desc = head + body + (_CONNECTIONS_HINT if connections_granted else "")
    if not listing:
        return desc
    if listing_form == "groups":
        return desc + (
            "\n\nConnected servers below: their tools ARE available through this bridge — "
            "search here first, never claim a capability is unavailable.\n\n" + listing)
    desc += "\n\nEvery tool listed below exists — never call it unavailable.\n\n"
    if listing_form == "mixed":
        desc += (
            "Servers marked 'names not listed' have tools too — find them via "
            f"`{TOOL_SEARCH_NAME}`.\n\n")
    return desc + listing


def bridge_tool_schemas(deferred_count: int, listing: Optional[str] = None,
                        listing_form: str = "", connections_granted: bool = False,
                        include_describe: bool = True) -> list[dict[str, Any]]:
    """Bridge tool schemas injected in place of deferred tools; kept short — every byte is paid
    every turn. ``listing`` is embedded in the tool_search description; per-tool forms say
    "skip search when you see the exact name", "groups" says search is mandatory.
    ``include_describe=False`` drops the ``tool_describe`` schema (one-shot compact bridge:
    ``tool_search(names=[...])`` already loads schemas in batch)."""
    schemas = [
        _bridge_schema(
            TOOL_SEARCH_NAME,
            _search_description(deferred_count, listing, listing_form, connections_granted,
                                include_describe=include_describe),
            {
                "exact_name": {
                    "type": "string",
                    "description": "Exact tool name to load + activate (precedence over names/queries).",
                },
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact tool names to load in batch (activates each).",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Keyword queries, one per capability (never a question).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max matches per query (default 5).",
                },
            },
            [],
        ),
    ]
    if include_describe:
        schemas.append(_bridge_schema(
            TOOL_DESCRIBE_NAME,
            f"Load full JSON schemas for tools from `{TOOL_SEARCH_NAME}` and activate them for "
            "direct calls. Batch every schema into one call.",
            {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact tool names (as returned by tool_search); a single string is accepted.",
                },
            },
            ["names"],
        ))
    schemas.append(_bridge_schema(
        TOOL_CALL_NAME,
        "Invoke activated deferred tools: `calls` = [{name, arguments}].",
        {
            "calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Exact tool name."},
                        "arguments": {"type": "object", "description": "Tool arguments."},
                    },
                    "required": ["name", "arguments"],
                },
                "description": "Independent deferred tool calls.",
            },
        },
        ["calls"],
    ))
    return schemas


@dataclass
class AssemblyResult:
    """Outcome of one assembly (tests and observability)."""
    tool_defs: list[dict[str, Any]]
    activated: bool
    deferred_count: int = 0
    deferred_tokens: int = 0
    threshold_tokens: int = 0
    # 0 = passthrough; 1 = bridge + per-tool listing; 2 = bare bridge / server summary only.
    tier: int = 0
    listing_form: str = "none"  # "full" | "names" | "mixed" | "groups" | "none"
    first_class_count: int = 0
    surface_tokens: int = 0
    surface_budget: int = 0
    hidden_count: int = 0
    visible_names: tuple[str, ...] = ()
    deferred_names: tuple[str, ...] = ()
    bridge_active: bool = False


def _assembly_split(tool_defs: list[dict[str, Any]], config: ToolSearchConfig,
                    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """(visible, deferrable, hidden_names) under *config*'s classification + exposure."""
    visible: list[dict[str, Any]] = []
    deferrable: list[dict[str, Any]] = []
    hidden: list[str] = []
    for td, name in zip(tool_defs, _tool_def_names(tool_defs)):
        tier = _policy_classify_tool_name(name, config)
        if tier == "hidden":
            hidden.append(name)
        elif tier == "second_class":
            deferrable.append(td)
        elif tier != "bridge":
            visible.append(td)
    return visible, deferrable, hidden


def _is_oneshot_session() -> bool:
    """Whether the current scope is a finite one-shot session (-z/-q). Fail-open False."""
    try:
        from agent.oneshot_footprint import is_single_query_session
        return bool(is_single_query_session())
    except Exception:  # health: allow BLE001 -- assembly must never fail on the probe
        return False


def assemble_tool_defs(tool_defs: list[dict[str, Any]], *, context_length: Optional[int] = None,
                       config: Optional[ToolSearchConfig] = None) -> AssemblyResult:
    """Tool-defs the model should see: passthrough when inactive, else second-class tools
    replaced by the three bridge tools. Idempotent — existing bridge tools are stripped first.
    One-shot sessions get a compact names-only listing and a 2-tool bridge (tool_search +
    tool_call), or with ``oneshot_disable_bridge`` no bridge at all (visible tools only)."""
    config = config or load_config()
    incoming = [td for td, name in zip(tool_defs, _tool_def_names(tool_defs))
                if name not in BRIDGE_TOOL_NAMES]
    visible, deferrable, hidden_names = _assembly_split(incoming, config)
    hidden_set = set(hidden_names)
    connections_granted = connections_in_scope(incoming)
    deferrable_tokens = estimate_tokens_from_schemas(deferrable)
    surface_tokens = estimate_tokens_from_schemas(
        [td for td, name in zip(incoming, _tool_def_names(incoming)) if name not in hidden_set])
    surface_budget = effective_surface_budget(config, context_length)
    oneshot = _is_oneshot_session()
    if oneshot and config.oneshot_disable_bridge:
        # Opt-in pure first-class surface for one-shot runs: no bridge, no deferred tools.
        names = tuple(n for n in _tool_def_names(visible) if n)
        return AssemblyResult(
            tool_defs=visible, activated=False, deferred_count=len(deferrable),
            deferred_tokens=deferrable_tokens,
            threshold_tokens=int((context_length or 0) * (config.threshold_pct / 100.0)), tier=0,
            first_class_count=len(visible), surface_tokens=surface_tokens,
            surface_budget=surface_budget, hidden_count=len(hidden_names),
            visible_names=names, deferred_names=tuple(_tool_def_names(deferrable)), bridge_active=False)
    if not should_activate(
        config, deferrable_tokens, context_length, deferrable_count=len(deferrable),
        connections_granted=connections_granted, surface_tokens=surface_tokens,
    ):
        passthrough = [td for td, name in zip(incoming, _tool_def_names(incoming)) if name not in hidden_set]
        names = tuple(n for n in _tool_def_names(passthrough) if n)
        return AssemblyResult(
            tool_defs=passthrough, activated=False, deferred_count=len(deferrable),
            deferred_tokens=deferrable_tokens,
            threshold_tokens=int((context_length or 0) * (config.threshold_pct / 100.0)), tier=0,
            first_class_count=len(visible), surface_tokens=surface_tokens,
            surface_budget=surface_budget, hidden_count=len(hidden_names),
            visible_names=names, deferred_names=tuple(_tool_def_names(deferrable)), bridge_active=False)
    always_load = set(getattr(config, "always_load", None) or ())
    base_first = set(config.effective_first_class_tools)

    def _whitelisted(name: str) -> bool:
        return (name in base_first or name in always_load
                or exposure_for_tool(name, config) == "direct")

    if surface_budget > 0:
        demote_names = sorted(
            (n for n in _tool_def_names(visible) if n and not _whitelisted(n)), reverse=True)
        for name in demote_names:
            if estimate_tokens_from_schemas(visible) <= surface_budget:
                break
            moved = next((td for td in visible if _fn(td).get("name", "") == name), None)
            if moved is None:
                continue
            visible = [td for td in visible if td is not moved]
            deferrable.append(moved)
    deferrable_tokens = estimate_tokens_from_schemas(deferrable)
    listing, listing_form = None, "none"
    listing_budget = listing_token_budget(config, context_length)
    if config.listing != "off":
        if oneshot and config.listing != "on":
            listing, listing_form = build_compact_catalog_listing(
                deferrable, max_tokens=listing_budget)
        else:
            listing, listing_form = build_catalog_listing_with_form(
                deferrable, max_tokens=listing_budget, include_describe=not oneshot)
    bridge = bridge_tool_schemas(len(deferrable), listing=listing, listing_form=listing_form,
                                 connections_granted=connections_granted,
                                 include_describe=not oneshot)
    tier = 1 if listing_form in ("full", "names", "mixed") else 2
    logger.info(
        "tool_search activated (tier %d): %d core/visible tools kept, %d deferred "
        "(~%d tokens), listing %s (budget ~%d tokens)",
        tier, len(visible), len(deferrable), deferrable_tokens, listing_form, listing_budget)
    visible_names = tuple(n for n in _tool_def_names(visible) if n)
    deferred_names = tuple(n for n in _tool_def_names(deferrable) if n)
    return AssemblyResult(
        tool_defs=visible + bridge, activated=True, deferred_count=len(deferrable),
        deferred_tokens=deferrable_tokens, threshold_tokens=listing_budget,
        tier=tier, listing_form=listing_form, first_class_count=len(visible),
        surface_tokens=surface_tokens, surface_budget=surface_budget,
        hidden_count=len(hidden_names), visible_names=visible_names,
        deferred_names=deferred_names, bridge_active=True)


def _clip_description(text: str, cap: int = 500) -> str:
    """Cap a record description, marking the cut so it reads as deliberate.

    A bare slice ends mid-word ("apply exponential bac") and looks like
    corruption; the ellipsis says "there is more — tool_describe has it".
    500 keeps 9 in 10 vendor connector descriptions whole and every first
    sentence (measured p90 575, first-sentence max 329 over 353 tools).
    """
    return text if len(text) <= cap else text[:cap] + "…"


def _shared_tool_record(entry: CatalogEntry) -> dict[str, Any]:
    """One record for the shared ``tools`` map (per-query groups carry names only);
    ``required`` lets the model attempt a trivial call without a ``tool_describe`` round-trip."""
    try:
        required = entry.schema["function"]["parameters"]["required"]
    except (TypeError, KeyError, AttributeError):
        required = []
    return {"source": entry.source, "source_name": entry.source_name,
            "tier": "second_class",
            "description": _clip_description(entry.description or ""),
            "required": [r[:64] for r in (required if isinstance(required, list) else [])
                         if isinstance(r, str)][:32]}


def _available_source_summary(catalog: list[CatalogEntry]) -> list[dict[str, Any]]:
    """Deterministic summaries of connected and declared unavailable sources."""
    from tools.tool_search_catalog import hidden_declared_sources

    counts = Counter(_listing_group_label(entry.source_name) for entry in catalog)
    rows = [{"name": name, "tool_count": counts[name]} for name in sorted(counts)]
    return sorted(rows + hidden_declared_sources(), key=lambda row: row["name"])


def _string_list_arg(args: dict[str, Any], key: str, *, dedupe: bool, max_items: int,
                     retry_hint: str) -> tuple[Optional[list[str]], Optional[str]]:
    """Read a list-of-strings bridge argument -> ``(items, error_json)``. A bare string (a
    common model slip) is a one-item list; rejects non-lists, all-blank lists, > ``max_items``."""
    raw = args.get(key)
    raw = [raw] if isinstance(raw, str) else raw
    if not isinstance(raw, list):
        return None, tool_error(f"{key} is required and must be an array of strings")
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and (not dedupe or text not in out):
            out.append(text)
    if not out:
        return None, tool_error(f"{key} is required and must contain at least one non-empty string")
    if len(out) > max_items:
        return None, tool_error(f"too many {key}: {len(out)} > max {max_items}. {retry_hint}")
    return out, None


def _record_activation(session_key: Optional[str], names: list[str]) -> list[str]:
    """Activate *names* for the session (skipped on stateless direct calls, session_key None)."""
    if session_key is None or not names:
        return []
    from agent.tool_search_activation import activate
    return activate(session_key, names)


def record_session_activation(session_key: Optional[str], names: list[str]) -> list[str]:
    """Public form of the bridge's activation record for a call accepted outside
    tool_search/tool_describe (an explicit ``tool_call`` naming the tool)."""
    return _record_activation(session_key, names)


def _activation_fields(new_names: list[str]) -> dict[str, Any]:
    """``activated`` always present (so callers can assert emptiness); ``next`` when useful."""
    payload: dict[str, Any] = {"activated": list(new_names)}
    if new_names:
        payload["next"] = (
            f"Activated: {', '.join(new_names)}. Call "
            f"{'them' if len(new_names) > 1 else 'it'} directly by name now.")
    return payload


def _full_tool_record(entry: CatalogEntry, *, description: str, parameters: Any) -> dict[str, Any]:
    record = _shared_tool_record(entry)
    record["description"] = description
    record["parameters"] = parameters if isinstance(parameters, dict) else {}
    return record


def _dispatch_exact_search(exact_name: str, *, catalog: list[CatalogEntry],
                           current_tool_defs: list[dict[str, Any]],
                           session_key: Optional[str], call: Optional[Any]) -> str:
    """``tool_search(exact_name=...)``: full schema + activation, or a self-correcting error."""
    entry, hits = find_exact_entry(catalog, exact_name)
    if entry is not None:
        fn = _fn(entry.schema)
        new_names = _record_activation(session_key, [entry.name])
        _record_search_metric(current_tool_defs, catalog=catalog, hits=1, outcome="hits")
        payload: dict[str, Any] = {
            "mode": "exact",
            "tools": {entry.name: _full_tool_record(
                entry, description=entry.description or "",
                parameters=fn.get("parameters", {}))},
        }
        payload.update(_activation_fields(new_names))
        return json.dumps(payload, ensure_ascii=False)
    if is_connector_name(exact_name) and connections_in_scope(current_tool_defs):
        remote_schemas, hosted_failure = remote_schemas_for(
            [exact_name], current_tool_defs, call=call)
        remote_fn = remote_schemas.get(exact_name)
        if isinstance(remote_fn, dict):
            _record_search_metric(current_tool_defs, hits=1, outcome="hits")
            payload = {"mode": "exact", "tools": {exact_name: {
                "source": "connector", "source_name": "", "tier": "second_class",
                "description": str(remote_fn.get("description", "")),
                "parameters": remote_fn.get("parameters", {}),
            }}, "activated": []}
            if hosted_failure:
                payload["connectors"] = connectors_unavailable(hosted_failure, verb="searched")
            return json.dumps(payload, ensure_ascii=False)
        if hosted_failure:
            _record_search_metric(current_tool_defs, hits=0, outcome="connector_unavailable")
            return tool_error(
                f"Connector tool '{exact_name}' could not be described right now.",
                connectors=connectors_unavailable(hosted_failure, verb="searched"))
    _record_search_metric(current_tool_defs, catalog=catalog, hits=0, outcome="no_hits")
    message = (f"Tool '{exact_name}' was not found among searchable deferred tools. "
               "Try a broader queries search (keywords, not a question), or check the name "
               "in the tool_search listing.")
    extra: dict[str, Any] = {
        "hint": "Deferred tools are only discoverable by tool_search; first-class tools are "
                "already in your tool list and need no search."}
    if len(hits) > 1:
        extra["candidates"] = sorted(h.name for h in hits)
        extra["hint"] = "That name is ambiguous; use one of the candidates."
    return tool_error(message, **extra)


def dispatch_tool_search(args: dict[str, Any], *, current_tool_defs: list[dict[str, Any]],
                         config: Optional[ToolSearchConfig] = None,
                         connector_search: Optional[Any] = None, call: Optional[Any] = None,
                         session_key: Optional[str] = None,
                         connector_describe: Optional[Any] = None) -> str:
    config = config or load_config()
    catalog = build_catalog(classify_tools(current_tool_defs, config)[1])
    exact_raw = args.get("exact_name")
    exact_name = str(exact_raw).strip() if exact_raw is not None else ""
    if exact_name:
        return _dispatch_exact_search(exact_name, catalog=catalog,
                                      current_tool_defs=current_tool_defs,
                                      session_key=session_key, call=call)
    raw_names = args.get("names")
    if isinstance(raw_names, str):
        raw_names = [raw_names] if raw_names.strip() else []
    if isinstance(raw_names, list) and any(str(n or "").strip() for n in raw_names):
        # Batch schema load — same behavior as tool_describe (activates every name).
        return dispatch_tool_describe(
            {"names": raw_names}, current_tool_defs=current_tool_defs, config=config,
            connector_describe=connector_describe, call=call, session_key=session_key)
    queries, err = _string_list_arg(args, "queries", dedupe=False, max_items=_MAX_QUERIES_PER_CALL,
                                    retry_hint="Retry with fewer, more targeted queries.")
    if err:
        if args.get("queries") is None:
            err = tool_error(
                "tool_search requires 'queries', 'names' or 'exact_name' (all were empty). "
                "Try exact_name=\"<tool>\" or queries=[\"<keywords>\"].",)
        _record_search_metric(current_tool_defs, hits=0, outcome="error")
        return err
    raw_limit = args.get("limit")
    limit = (config.search_default_limit if raw_limit is None
             else _clamped_int(raw_limit, config.search_default_limit, 1, config.max_search_limit))
    remote_entries: list[list[CatalogEntry]] = [[] for _ in queries]
    hosted_failure: Optional[str] = None
    if connections_in_scope(current_tool_defs):
        remote_entries, hosted_failure = connector_entries_by_group(
            queries, connector_search=connector_search, call=call)
    results: list[dict[str, Any]] = []
    tools_map: dict[str, dict[str, Any]] = {}
    local_hits: list[str] = []
    local_names = {e.name for e in catalog}
    available_sources = _available_source_summary(catalog)
    for position, query in enumerate(queries):
        corpus = catalog + remote_entries[position]
        hits = search_catalog(corpus, query, limit=limit)
        for h in hits:
            tools_map.setdefault(h.name, _shared_tool_record(h))
            if h.name in local_names and h.name not in local_hits:
                local_hits.append(h.name)
        matches = [h.name for h in hits]
        group: dict[str, Any] = {"query": query, "matches": matches}
        if not matches and available_sources:
            group["available_sources"] = available_sources
            group["hint"] = (
                "This query returned no lexical matches, but the sources above "
                "are connected and their tools remain available. Retry "
                "tool_search with the service name plus a concrete action or "
                "object before concluding the capability is unavailable.")
        results.append(group)
    remote_count = sum(1 for name in tools_map if is_connector_name(name))
    new_names = _record_activation(session_key, local_hits)
    payload: dict[str, Any] = {"queries": queries, "total_available": len(catalog) + remote_count,
                               "results": results, "tools": tools_map}
    payload.update(_activation_fields(new_names))
    if hosted_failure:
        payload["connectors"] = connectors_unavailable(hosted_failure, verb="searched")
    _record_search_metric(current_tool_defs, catalog=catalog, hits=len(tools_map),
                          outcome="connector_unavailable" if hosted_failure else "hits" if tools_map else "no_hits")
    return json.dumps(payload, ensure_ascii=False)


def _record_search_metric(current_tool_defs: list[dict[str, Any]], *, hits: int, outcome: str,
                          catalog: Optional[list[CatalogEntry]] = None) -> None:
    """One ``hermes.tool_search.count`` row: which corpora the search read, never the query."""
    from hermes_cli.observability.shared_metrics_events import record_tool_search

    local = bool(catalog if catalog is not None else _deferrable_in(current_tool_defs))
    hosted = connections_in_scope(current_tool_defs)
    scope = "both" if local and hosted else "connector" if hosted else "local"
    record_tool_search(scope=scope, hits=hits, outcome=outcome)


def dispatch_tool_describe(args: dict[str, Any], *, current_tool_defs: list[dict[str, Any]],
                           config: Optional[ToolSearchConfig] = None,
                           connector_describe: Optional[Any] = None, call: Optional[Any] = None,
                           session_key: Optional[str] = None) -> str:
    config = config or load_config_readonly()
    names, err = _string_list_arg(
        args, "names", dedupe=True, max_items=_MAX_DESCRIBE_NAMES_PER_CALL,
        retry_hint="Retry with fewer names per call.")
    if err:
        return err
    deferrable = classify_tools(current_tool_defs, config)[1]
    by_name = {name: _fn(td) for td, name in zip(deferrable, _tool_def_names(deferrable)) if name}
    remote_schemas, hosted_failure = remote_schemas_for(names, current_tool_defs, connector_describe, call=call)

    tools: dict[str, dict[str, Any]] = {}
    not_found: list[str] = []
    undescribed: list[str] = []
    errors: dict[str, str] = {}
    activated_names: list[str] = []
    session_names = session_tool_names(current_tool_defs)
    for name in names:
        fn = by_name.get(name)
        remote_fn = remote_schemas.get(name)
        if fn is not None:
            tools[name] = {"description": fn.get("description", ""),
                           "parameters": fn.get("parameters", {}),
                           "tier": "second_class"}
            activated_names.append(name)
        elif isinstance(remote_fn, dict):
            tools[name] = {"description": str(remote_fn.get("description", "")),
                           "parameters": remote_fn.get("parameters", {}),
                           "tier": "second_class"}
        elif is_connector_name(name):
            (undescribed if hosted_failure else not_found).append(name)
        elif unavailable := session_unavailable_error(name, session_names):
            # A core tool absent here, deferred or not: tool_search cannot surface it.
            errors[name] = unavailable
        elif _registry_entry(name) is not None and not is_deferrable_tool_name(name, config):
            # Registered but first-class/bridge: a real name, wrong door.
            errors[name] = not_deferrable_error(name, session_names)
        else:
            not_found.append(name)
    result: dict[str, Any] = {"tools": tools}
    result.update(_activation_fields(_record_activation(session_key, activated_names)))
    if not_found:
        result["not_found"] = not_found
        result["hint"] = "Names in not_found are not currently available. Re-run tool_search to refresh."
    if errors:
        result["errors"] = errors
    if hosted_failure:
        result["connectors"] = connectors_unavailable(hosted_failure, verb="described", names=undescribed)
    return json.dumps(result, ensure_ascii=False)


def scoped_deferrable_names(tool_defs: list[dict[str, Any]]) -> frozenset[str]:
    """Second-class names in the *pre-assembly* ``tool_defs`` of the session scope — the
    universe ``tool_call`` may reach. Gates bridge dispatch AND the executor unwrap so a
    restricted session cannot invoke an out-of-scope tool via the bridge."""
    config = load_config_readonly()
    return frozenset(n for n in _tool_def_names(tool_defs)
                     if n and is_deferrable_tool_name(n, config))


def out_of_scope_reason(name: str) -> Optional[str]:
    """Fail-fast reason for a registered session-gated GUI tool outside this session's
    scope (#120413). The generic scope block ("not available ... Use tool_search") sends
    the model on a round-trip tool_search can never satisfy — the tool is not in this
    session's catalog at all. Name the missing surface instead. None for anything else
    (the generic message still applies). Fail-open: never raises."""
    try:
        if _registry_toolset(name) in _DIRECT_SURFACE_TOOLSETS:
            return (f"'{name}' needs a desktop-app session with a GUI surface (preview/terminal panes). "
                    "This session has none: use it only from the Hermes desktop app, not via tool_search.")
    except Exception:
        pass
    return None


def scope_block_reason(name: str) -> str:
    """Block message for a ``tool_call`` naming a tool outside the session's scope. A core tool
    (deferred by ``defer:`` or not) names its real reason, since tool_search cannot surface it
    here; anything else keeps the search hint."""
    return (out_of_scope_reason(name)
            or (unavailable_in_session_reason(name)
                if name in _core_tool_names() and _registry_entry(name) is not None else None)
            or f"'{name}' is not available in this session. Use tool_search to find tools you can call.")


def resolve_underlying_call(args: dict[str, Any], session_tool_names: Optional[Iterable[str]] = None,
                            session_key: Optional[str] = None,
                            config: Optional[ToolSearchConfig] = None,
                            ) -> tuple[Optional[str], dict[str, Any], Optional[str]]:
    """Parse a ``tool_call`` invocation into (underlying_name, args, error_msg).

    Used by:
    * the dispatcher in ``model_tools.handle_function_call``,
    * the display layer (so the activity feed shows the underlying tool),
    * the trajectory recorder.

    A connector-only batch resolves
    to ``(CONNECTOR_BATCH_SENTINEL, {"calls": [...]}, None)``: the batch is
    one dispatch unit owned by the ``model_tools`` bridge branch, and the
    sentinel is what planners/display layers see. A single local entry keeps
    the historical single-tool contract unchanged.

    ``session_tool_names`` is the session's own tool list, when the caller has it. Passed
    through so a core tool this session cannot reach reports *unavailable* rather than
    "call it directly" — the static core list cannot tell the two apart.

    ``session_key`` (when not None) enables the activation gate: a second-class tool
    that tool_search/tool_describe has not mentioned in this session is rejected with
    the self-correcting "Call tool_search first" message. Display-only callers omit it.

    On parse error, returns ``(None, {}, error_message)``.
    """
    config = config or load_config_readonly()
    entries, err = normalize_tool_call_entries(args)
    if err:
        return None, {}, err

    if len(entries) > 1 and any(not is_connector_name(e["name"]) for e in entries):
        return None, {}, local_batch_error(entries)
    if is_connector_name(entries[0]["name"]):
        return CONNECTOR_BATCH_SENTINEL, {"calls": entries}, None

    name = entries[0]["name"]
    raw_args = entries[0]["arguments"]
    unavailable = session_unavailable_error(name, session_tool_names)
    if unavailable:
        return None, {}, unavailable
    if not is_deferrable_tool_name(name, config):
        return None, {}, not_deferrable_error(name, session_tool_names)
    # No activation gate here: an explicit ``tool_call`` naming a deferred tool is the model
    # reaching for it through the bridge (the name came from a listing, a describe, or the
    # conversation). The gate guards *bare-name* direct calls whose name the bridge hid from
    # tools[]; the dispatcher records the activation for the accepted call instead.
    return name, raw_args, None


__all__ = [
    "BRIDGE_TOOL_NAMES",
    "CONNECTOR_BATCH_SENTINEL",
    "TOOL_CALL_NAME",
    "TOOL_DESCRIBE_NAME",
    "TOOL_SEARCH_NAME",
    "AssemblyResult",
    "CatalogEntry",
    "ToolSearchConfig",
    "assemble_tool_defs",
    "bridge_tool_schemas",
    "build_catalog",
    "build_catalog_listing_with_form",
    "classify_tools",
    "dispatch_tool_describe",
    "dispatch_tool_search",
    "estimate_tokens_from_schemas",
    "is_bridge_tool",
    "is_connector_name",
    "is_deferrable_tool_name",
    "listing_token_budget",
    "load_config",
    "normalize_tool_call_entries",
    "out_of_scope_reason",
    "resolve_underlying_call",
    "scope_block_reason",
    "scoped_deferrable_names",
    "search_catalog",
    "should_activate",
    "validate_deferred_call_args",
]
