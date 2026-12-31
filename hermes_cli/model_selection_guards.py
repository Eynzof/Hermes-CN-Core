"""Unified selection-time guard registry for model switching surfaces.

Guard modules (``model_cost_guard``, ``model_data_policy_guard``) keep their public APIs — existing
tests and mock patch points remain valid; this module only aggregates them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from agent.models_dev import ModelInfo


@dataclass(frozen=True)
class SelectionWarning:
    """A selection-time warning a surface must confirm before applying."""

    kind: str  # "cost" | "data_policy" | "context_cache" | future guard kinds
    title: str
    model: str
    provider: str
    message: str
    details: dict[str, Any] = field(default_factory=dict, hash=False)
    warnings: tuple[SelectionWarning, ...] = ()


def warning_to_wire_dict(warning: SelectionWarning) -> dict[str, Any]:
    """[CN-fork] P-231: expose only renderable fields, never the guard's inputs or credentials."""
    return {
        "kind": warning.kind, "title": warning.title, "message": warning.message,
        "model": warning.model, "provider": warning.provider, "details": dict(warning.details),
    }


def confirmation_warnings(warning: SelectionWarning) -> list[dict[str, Any]]:
    """Keep the prompt's order without asking a guard (or a pricing source) twice."""
    if not isinstance(warning, SelectionWarning):  # legacy message-only payloads
        return []
    return [warning_to_wire_dict(item) for item in warning.warnings or (warning,)]


@dataclass(frozen=True)
class SelectionContext:
    """Live-session facts a surface threads into the registry. Model-only guards (cost, data-policy)
    ignore it; guards about the *switch itself* (context-cache) need the size of the conversation at
    stake and the model it is currently on. Surfaces without a live agent omit it and those guards
    stay silent."""

    context_tokens: Optional[int] = None
    current_model: Optional[str] = None


def selection_context_for_agent(agent: object) -> Optional[SelectionContext]:
    """:class:`SelectionContext` from a live ``AIAgent``.

    Uses the compressor's measured ``last_prompt_tokens`` (what the provider billed
    on the latest turn). ``session_prompt_tokens`` is a lifetime sum and is not live
    occupancy, so it is not a fallback (#126343). ``None`` when no positive
    measurement exists — the guard stays silent rather than guess."""
    if agent is None:
        return None
    try:
        cc = getattr(agent, "context_compressor", None)
        tokens = int(getattr(cc, "last_prompt_tokens", 0) or 0) if cc else 0
    except Exception:
        tokens = 0
    if tokens <= 0:
        return None
    return SelectionContext(context_tokens=tokens, current_model=getattr(agent, "model", "") or None)


def _wrap(kind: str, title: str, warning, model_name: str, provider: Optional[str], **details: Any):
    """Lift a raw guard payload into a :class:`SelectionWarning` (None passes through). Duck-typed:
    payloads may carry only ``.message``."""
    if warning is None:
        return None
    return SelectionWarning(
        kind=kind, title=title, model=getattr(warning, "model", model_name),
        provider=getattr(warning, "provider", provider or ""), message=warning.message, details=details)


def _cost_guard(
    model_name: str, provider: Optional[str], base_url: Optional[str], api_key: Optional[str],
    model_info: Optional[ModelInfo], ctx: Optional[SelectionContext] = None, *,
    allow_network: bool = True) -> Optional[SelectionWarning]:
    from hermes_cli.model_cost_guard import (
        GPT55_PRO_OPENROUTER_ID, INPUT_COST_WARNING_THRESHOLD, OUTPUT_COST_WARNING_THRESHOLD,
        expensive_model_warning,
    )

    warning = expensive_model_warning(
        model_name, provider=provider, base_url=base_url, api_key=api_key, model_info=model_info,
        allow_network=allow_network)
    if warning is None:
        return None
    input_cost = getattr(warning, "input_cost_per_million", None)
    output_cost = getattr(warning, "output_cost_per_million", None)
    details = {
        "input_cost_per_million": f"{input_cost:.2f}" if input_cost is not None else None,
        "output_cost_per_million": f"{output_cost:.2f}" if output_cost is not None else None,
        "input_threshold": str(INPUT_COST_WARNING_THRESHOLD),
        "output_threshold": str(OUTPUT_COST_WARNING_THRESHOLD),
        "source": getattr(warning, "source", "unknown"),
    }
    if model_name.strip().lower() == GPT55_PRO_OPENROUTER_ID:
        details["suggested_model"] = "openai/gpt-5.5"
    return _wrap("cost", "Expensive Model Warning", warning, model_name, provider, **details)


def _data_policy_guard(
    model_name: str, provider: Optional[str], base_url: Optional[str], api_key: Optional[str],
    model_info: Optional[ModelInfo], ctx: Optional[SelectionContext] = None) -> Optional[SelectionWarning]:
    from hermes_cli.model_data_policy_guard import META_CONTRIBUTOR_DOCS_URL, data_training_warning

    warning = data_training_warning(model_name, provider=provider, base_url=base_url)
    return _wrap("data_policy", "Data-Training Tier Warning", warning, model_name, provider,
                 policy_kind="meta_contributor", docs_url=META_CONTRIBUTOR_DOCS_URL)


# Context-token threshold above which a mid-session switch asks for confirmation: providers key
# prompt caches per model, so the first call after a switch re-reads the whole context uncached.
DEFAULT_CONTEXT_CACHE_SWITCH_THRESHOLD = 100_000


def _context_cache_threshold() -> int:
    """``model.switch_context_confirm_tokens`` from config.yaml (0 disables), else the default."""
    try:
        from hermes_cli.config import load_config

        model_cfg = (load_config() or {}).get("model", {})
        raw = model_cfg.get("switch_context_confirm_tokens") if isinstance(model_cfg, dict) else None
        if raw is not None:
            return max(0, int(raw))
    except Exception:
        pass
    return DEFAULT_CONTEXT_CACHE_SWITCH_THRESHOLD


def _context_cache_guard(
    model_name: str, provider: Optional[str], base_url: Optional[str], api_key: Optional[str],
    model_info: Optional[ModelInfo], ctx: Optional[SelectionContext] = None) -> Optional[SelectionWarning]:
    """Confirm a mid-session switch that abandons a large cached context. Fires only when the surface
    supplied live facts showing the active context at/above the threshold; smaller sessions, sessions
    with no measured size and same-model re-selects (cache stays warm) are silent."""
    if ctx is None or not ctx.context_tokens:
        return None
    target = (model_name or "").strip()
    current = (ctx.current_model or "").strip()
    if not target or (current and target == current):
        return None
    threshold = _context_cache_threshold()
    tokens = int(ctx.context_tokens)
    if threshold <= 0 or tokens < threshold:
        return None
    message = "\n".join([
        "!!! LARGE CONTEXT MODEL SWITCH !!!",
        "",
        f"This session holds ~{tokens:,} tokens of context.",
        f"Switching to {target} makes the next reply re-read all of it uncached (providers key "
        "prompt caches per model) — a one-time full-price input cost.",
        "",
        f"Threshold: model.switch_context_confirm_tokens (currently {threshold:,}; 0 disables this check).",
        "Confirm only if you intend to switch now."])
    return SelectionWarning(
        kind="context_cache", title="Large Context Switch Warning", model=target,
        provider=(provider or "").strip(), message=message,
        details={"context_tokens": tokens, "threshold": threshold})


# Registry, evaluated in order. Add new guard classes here — never at the
# individual surfaces.
_GUARDS = (_cost_guard, _data_policy_guard, _context_cache_guard)


def selection_warnings(
    model_name: str, *, provider: Optional[str] = None, base_url: Optional[str] = None,
    api_key: Optional[str] = None, model_info: Optional[ModelInfo] = None,
    include_kinds: Optional[Iterable[str]] = None,
    selection_context: Optional[SelectionContext] = None,
    allow_network: bool = True) -> list[SelectionWarning]:
    """Warnings from every registered guard (empty in the common case). ``include_kinds`` restricts
    which kinds are returned; ``selection_context`` carries live-session facts for switch-aware guards.
    Guard exceptions are swallowed — never break model selection.

    CN P-028: ``allow_network=False`` keeps the cost guard on the models.dev
    cache / bundled snapshot so a model switch never blocks on the network.
    Switch surfaces (cli.py, tui_gateway/server.py) pass it; without the
    parameter here those calls raised TypeError and no guard ever fired."""
    wanted = set(include_kinds) if include_kinds is not None else None
    results: list[SelectionWarning] = []
    for guard in _GUARDS:
        try:
            if guard is _cost_guard:
                warning = guard(model_name, provider, base_url, api_key, model_info, selection_context,
                                allow_network=allow_network)
            else:
                warning = guard(model_name, provider, base_url, api_key, model_info, selection_context)
        except Exception:
            continue
        if warning is not None and (wanted is None or warning.kind in wanted):
            results.append(warning)
    return results


def combined_message(warnings: list[SelectionWarning]) -> str:
    """One confirm-prompt body for several warnings (one prompt beats two sequential ones)."""
    return "\n\n".join(w.message for w in warnings)


def combined_selection_warning(
    model_name: str, *, provider: Optional[str] = None, base_url: Optional[str] = None,
    api_key: Optional[str] = None, model_info: Optional[ModelInfo] = None,
    selection_context: Optional[SelectionContext] = None,
    allow_network: bool = True,
) -> Optional[SelectionWarning]:
    """Drop-in for ``expensive_model_warning`` call sites: ``None``, the single warning, or a merged
    ``kind="multiple"`` warning stacking every message."""
    warnings = selection_warnings(
        model_name, provider=provider, base_url=base_url, api_key=api_key, model_info=model_info,
        selection_context=selection_context, allow_network=allow_network)
    if not warnings:
        return None
    if len(warnings) == 1:
        return warnings[0]
    return SelectionWarning(
        kind="multiple", title="Model Selection Warning", model=warnings[0].model,
        provider=warnings[0].provider, message=combined_message(warnings), warnings=tuple(warnings))
