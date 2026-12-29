"""Token-budgeted, usage-ranked renderer for the system prompt's ``<available_skills>`` block.

The skills index is frozen into the system prompt for the life of a conversation, so every byte
counts.  Pinned skills (``hermes-agent`` plus ``skills.auto_load`` names) always keep a full
description; the rest are ranked by a deterministic usage tier (30-day half-life decayed
weights from ``tools.skill_usage.decayed_usage_weights``, quantized to integer tiers so tiny
timestamp drift cannot reorder rows) and greedily given full descriptions while the index lines
stay inside ``skills.catalog_max_tokens`` / ``catalog_budget_pct``.  Every skill name is always
emitted: the remainder of a category renders on its existing ``[names only]: a, b, c`` line,
which ``agent/skills_index_delta.py`` parses.

Budgeting is evaluated only when the prompt is built (session start / compaction rebuild);
mid-session skill changes flow through the delta notes.  ``catalog_max_tokens: 0`` or
``catalog_budget_pct: 0`` disables budgeting and restores the legacy alphabetical render
byte-for-byte.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

_DEFAULT_PCT = 2.0
_DEFAULT_MAX_TOKENS = 5000
_DEFAULT_DESC_MAX_CHARS = 1024
_CHARS_PER_TOKEN = 4

_LAST_WHITESPACE_RE = re.compile(r"\s\S*$")
_CLIP_TRAIL_RE = re.compile(r"[\s.,;:\-\u2013\u2014(/]+$")


@dataclass(frozen=True)
class CatalogConfig:
    """Clamped skills-catalog budget knobs for one prompt build."""
    budget_pct: float
    max_tokens: int
    desc_max_chars: int
    enabled: bool


def _safe_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _raw_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def load_budget_config(config_skills: Any = None) -> CatalogConfig:
    """Read ``skills.catalog_*`` with safe clamping (typos fall back to the defaults).

    ``catalog_max_tokens: 0`` (or ``catalog_budget_pct: 0``) disables budgeting.
    """
    raw = config_skills
    if raw is None:
        try:
            from hermes_cli.config import load_config
            raw = (load_config() or {}).get("skills")
        except Exception:  # health: allow BLE001 -- an unreadable config reads as defaults (budget on)
            raw = None
    raw = raw if isinstance(raw, dict) else {}
    pct = max(0.0, min(20.0, _safe_float(raw.get("catalog_budget_pct", _DEFAULT_PCT), _DEFAULT_PCT)))
    max_raw = _raw_int(raw.get("catalog_max_tokens", _DEFAULT_MAX_TOKENS), _DEFAULT_MAX_TOKENS)
    max_tokens = 0 if max_raw <= 0 else max(200, min(20000, max_raw))
    desc_max_chars = max(60, min(2048, _raw_int(raw.get("catalog_desc_max_chars", _DEFAULT_DESC_MAX_CHARS),
                                                _DEFAULT_DESC_MAX_CHARS)))
    return CatalogConfig(budget_pct=pct, max_tokens=max_tokens, desc_max_chars=desc_max_chars,
                         enabled=pct > 0.0 and max_tokens > 0)


def build_budget(context_length: Any, config: Any = None) -> int:
    """``min(int(context_length * pct / 100), max_tokens)``; unknown context uses max_tokens.

    Returns 0 when budgeting is disabled (either knob is 0).
    """
    if config is None:
        config = load_budget_config()
    if isinstance(config, Mapping):
        pct = max(0.0, min(20.0, _safe_float(config.get("catalog_budget_pct"), _DEFAULT_PCT)))
        max_raw = _raw_int(config.get("catalog_max_tokens", _DEFAULT_MAX_TOKENS), _DEFAULT_MAX_TOKENS)
        max_tokens = 0 if max_raw <= 0 else max(200, min(20000, max_raw))
        enabled = pct > 0.0 and max_tokens > 0
    else:
        pct, max_tokens, enabled = config.budget_pct, config.max_tokens, config.enabled
    if not enabled:
        return 0
    if isinstance(context_length, int) and not isinstance(context_length, bool) and context_length > 0:
        return max(0, min(int(context_length * pct / 100.0), max_tokens))
    return max_tokens


def pinned_skill_names(config_skills: Any = None) -> frozenset[str]:
    """Skills that always keep a full description: ``hermes-agent`` + ``skills.auto_load``."""
    raw = config_skills
    if raw is None:
        try:
            from hermes_cli.config import load_config
            raw = (load_config() or {}).get("skills")
        except Exception:  # health: allow BLE001 -- only hermes-agent stays pinned when the config is unreadable
            raw = None
    pinned = {"hermes-agent"}
    if isinstance(raw, dict):
        auto_load = raw.get("auto_load") or []
        if isinstance(auto_load, (list, tuple, set)):
            pinned.update(str(n).strip() for n in auto_load if str(n).strip())
    return frozenset(pinned)


def usage_tier(weight: float) -> int:
    """Coarse deterministic tier: 0 for no usage, else min(4, int(log2(w + 1)))."""
    try:
        weight = float(weight)
    except (TypeError, ValueError):
        return 0
    if weight <= 0:
        return 0
    return min(4, int(math.log2(weight + 1.0)))


def estimate_tokens(text: str) -> int:
    """Same chars/4 rule as tools/tool_search.py::estimate_tokens_from_schemas."""
    return math.ceil(len(text) / _CHARS_PER_TOKEN)


def clip_description(desc: str, limit: int = _DEFAULT_DESC_MAX_CHARS) -> str:
    """*desc* fitted to *limit* chars at a word boundary (mirrors clip_skill_description)."""
    limit = max(8, int(limit))
    if len(desc) <= limit:
        return desc
    head = desc[:limit - 2]
    boundary = _LAST_WHITESPACE_RE.search(head)
    if not boundary or boundary.start() == 0:
        return desc[:limit - 3] + "..."
    return _CLIP_TRAIL_RE.sub("", head[:boundary.start()]) + "..."


def _normalize_categories(skills_by_category: Mapping[str, Iterable[Any]]) -> dict[str, dict[str, tuple[str, str]]]:
    """``{category: {name: (short_desc, long_desc)}}`` with first-entry-wins precedence."""
    categories: dict[str, dict[str, tuple[str, str]]] = {}
    for category in sorted(skills_by_category):
        entries = list(skills_by_category[category] or ())
        rows: dict[str, tuple[str, str]] = {}
        for item in sorted(entries, key=lambda x: str(x[0]) if isinstance(x, (tuple, list)) else str(x)):
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                name = str(item[0])
                short = str(item[1] or "")
                long = str(item[2] or "") if len(item) >= 3 else short
            else:
                name, short, long = str(item), "", ""
            rows.setdefault(name, (short, long))
        categories[category] = rows
    return categories


def _names_only_note(unloadable: Iterable[str]) -> str:
    """Trailing note for a one-shot names-only index: only the unloadable-copy caveat survives."""
    unloadable = list(unloadable or ())
    if not unloadable:
        return ""
    return (f"\n(A copy of {', '.join(unloadable)} is not listed: it shares both its name and its path "
            "with a different skill in the same skills directory tier (e.g. another external_dirs entry), "
            "so skill_view cannot load it — rename one.)")


def _render_all_names(categories: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Every skill on ONE ``[names only]:`` row — the row shape ``skills_index_delta`` parses."""
    names = sorted({name for rows in categories.values() for name in rows})
    return [f"  [names only]: {', '.join(names)}"] if names else []


def _hidden_note(demoted: frozenset[str], unloadable: Iterable[str], *, compact_categories: Any) -> str:
    note = (
        "\n(Categories marked [names only] are outside the current coding "
        "context, so their descriptions are omitted — the skills work "
        "normally and load with skill_view(name) as usual.)"
    ) if demoted else ""
    unloadable = list(unloadable or ())
    if unloadable:
        note += (f"\n(A copy of {', '.join(unloadable)} is not listed: it shares both its name and its path "
                 "with a different skill in the same skills directory tier (e.g. another external_dirs entry), "
                 "so skill_view cannot load it — rename one.)")
    return note


def _compose(index_lines: list[str], available_tools: Optional[set[str]], hidden_note: str,
             *, names_only: bool = False) -> str:
    from agent.oneshot_footprint import (
        ONESHOT_SKILLS_LOAD_GUIDANCE, ONESHOT_SKILLS_NAMES_ONLY_GUIDANCE, is_single_query_session,
    )
    if names_only:
        return (
            ONESHOT_SKILLS_NAMES_ONLY_GUIDANCE
            + "<available_skills>\n" + "\n".join(index_lines) + "\n</available_skills>"
            + hidden_note
        )
    if is_single_query_session():
        return (
            ONESHOT_SKILLS_LOAD_GUIDANCE
            + "\n<available_skills>\n" + "\n".join(index_lines) + "\n</available_skills>"
            + hidden_note
        )
    basic_tools = "terminal" if available_tools is not None and "web_search" not in available_tools else "web_search or terminal"
    return (
        "## Skills\n"
        "Scan the skills below before replying: one that matches even partially is a MUST-load — call "
        "skill_view(name) and follow it. Skills carry the commands, pitfalls, conventions and quality bar "
        "this environment expects, so load one even when you could handle the task with basic tools "
        f"({basic_tools}) or already know the domain.\n"
        "Broken or incomplete skill? Fix it with skill_manage(action='patch') before finishing, and offer to "
        "save a hard-won workflow as a new skill.\n"
        "\n"
        "<available_skills>\n"
        + "\n".join(index_lines) + "\n"
        "</available_skills>\n\n"
        "Load nothing only when no skill is genuinely relevant to the task."
        + hidden_note
    )


def _render_legacy(categories: dict[str, dict[str, tuple[str, str]]], demoted: frozenset[str]) -> list[str]:
    lines: list[str] = []
    for category in sorted(categories):
        rows = categories[category]
        if category in demoted:
            lines.append(f"  {category} [names only]: {', '.join(sorted(rows))}")
            continue
        indent = "  " if len(rows) == 1 else "    "
        if len(rows) > 1:
            lines.append(f"  {category}:")
        lines.extend(
            f"{indent}- {name}: {short}" if short else f"{indent}- {name}"
            for name, (short, _long) in sorted(rows.items())
        )
    return lines


def _render_lines(categories: dict[str, dict[str, tuple[str, str]]], demoted: frozenset[str],
                  described: Mapping[str, str]) -> list[str]:
    """Budgeted index lines: described rows as today, the category remainder names-only."""
    lines: list[str] = []
    for category in sorted(categories):
        rows = categories[category]
        if category in demoted:
            lines.append(f"  {category} [names only]: {', '.join(sorted(rows))}")
            continue
        described_names = [name for name in sorted(rows) if name in described]
        if not described_names:
            lines.append(f"  {category} [names only]: {', '.join(sorted(rows))}")
            continue
        names_only = [name for name in sorted(rows) if name not in described]
        if len(rows) == 1:
            name = described_names[0]
            desc = described[name]
            lines.append(f"  - {name}: {desc}" if desc else f"  - {name}")
            continue
        lines.append(f"  {category}:")
        for name in described_names:
            desc = described[name]
            lines.append(f"    - {name}: {desc}" if desc else f"    - {name}")
        if names_only:
            lines.append(f"    [names only]: {', '.join(names_only)}")
    return lines


def render_skills_index(
    skills_by_category: Mapping[str, Iterable[Any]],
    *,
    compact_categories: Optional[frozenset[str]] = None,
    available_tools: Optional[set[str]] = None,
    unloadable: Iterable[str] = (),
    pinned_names: Iterable[str] = (),
    weights: Optional[Mapping[str, float]] = None,
    budget_tokens: int = 0,
    desc_max_chars: int = _DEFAULT_DESC_MAX_CHARS,
    names_only: bool = False,
) -> str:
    """Render the ``## Skills`` block (same return contract as the legacy renderer).

    ``budget_tokens <= 0`` reproduces the legacy alphabetical render byte-for-byte.
    ``names_only`` demotes EVERY category to a names line (one-shot coding index): the same
    ``[names only]:`` rows ``skills_index_delta`` already parses, without any description.
    """
    if not skills_by_category:
        return ""
    categories = _normalize_categories(skills_by_category)
    if names_only:
        return _compose(_render_all_names(categories), available_tools,
                        _names_only_note(unloadable), names_only=True)
    demoted = frozenset(cat for cat in categories if cat.split("/", 1)[0] in (compact_categories or frozenset()))
    hidden_note = _hidden_note(demoted, unloadable, compact_categories=compact_categories)
    if not budget_tokens or budget_tokens <= 0:
        return _compose(_render_legacy(categories, demoted), available_tools, hidden_note)

    pinned = frozenset(pinned_names or ())
    weights = weights or {}
    desc_limit = max(60, int(desc_max_chars or _DEFAULT_DESC_MAX_CHARS))
    described: dict[str, str] = {}
    candidates: list[tuple[str, str]] = []  # (name, clipped long description) for non-demoted rows
    for category in sorted(categories):
        if category in demoted:
            continue
        for name, (short, long) in sorted(categories[category].items()):
            desc = clip_description(long or short, desc_limit)
            if desc:
                candidates.append((name, desc))
    # Pinned skills always keep their full description.
    for name, desc in candidates:
        if name in pinned:
            described[name] = desc
    baseline_lines = _render_lines(categories, demoted, {})
    baseline_tokens = estimate_tokens("\n".join(baseline_lines))
    running = baseline_tokens
    ranked = sorted(
        ((name, desc) for name, desc in candidates if name not in described),
        key=lambda item: (-usage_tier(weights.get(item[0], 0.0)), item[0]),
    )
    for name, desc in ranked:
        delta = estimate_tokens(f"- {name}: {desc}") - estimate_tokens(name)
        if running + delta <= budget_tokens:
            described[name] = desc
            running += delta
    lines = _render_lines(categories, demoted, described)
    # The line-layout estimate is approximate (headers appear once a category describes a row):
    # trim the lowest-ranked non-pinned descriptions until the rendered index fits the budget.
    order = [name for name, _desc in reversed(ranked) if name in described]
    while estimate_tokens("\n".join(lines)) > budget_tokens and order:
        victim = order.pop(0)
        if victim in pinned:
            continue
        described.pop(victim, None)
        lines = _render_lines(categories, demoted, described)
    return _compose(lines, available_tools, hidden_note)
