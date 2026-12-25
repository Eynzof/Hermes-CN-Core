"""Lean-summary sections of the context compressor: verbatim user messages, the recovery footer
and the LLM-free anchor index.

Split out of ``agent/context_compressor.py`` (file-size ratchet); the facade re-exports every
name, so ``from agent.context_compressor import ...`` is unchanged.
"""
from __future__ import annotations

from typing import Any

from agent.compression_marker import ELISION_MARKER_MAX_LEN, elide
from agent.re_compat import re

# Newest-first budget, straddler truncated; lives inside the single summary message.
_LEAN_USER_MESSAGES_BUDGET_CHARS = 24_000  # ~6K tokens
_LEAN_USER_MESSAGE_MAX_CHARS = 4_000
_LEAN_USER_MESSAGES_HEADING = "## User Messages (verbatim, newest first)"
_LEAN_RECOVERY_HEADING = "## Context Recovery"
_SYNTHETIC_USER_ROW_PREFIXES = (
    "[System:", "[CONTEXT", "[PRIOR CONTEXT", "[IMPORTANT: Background", "[Your active task list",
    "[Planning state preserved", "[ASYNC DELEGATION", "[OUT-OF-BAND", "Cronjob Response:",
)


def _synthetic_user_row(content: str) -> bool:
    """True for scaffolding user rows that carry no real user words."""
    if not isinstance(content, str) or not content.strip():
        return True
    return content.lstrip().startswith(_SYNTHETIC_USER_ROW_PREFIXES)


def _typed_user_text(content: str) -> str:
    """A ``/skill``, bundle or auto-load turn as the user typed it (``/skill do X``); other text unchanged.
    Its inline skill body is not the user's words — it is carried by a ``[SKILL_PRUNED: ...]`` marker instead."""
    from agent.skill_commands import skills_loaded_by_scaffold
    from session_rules.turns import describe_skill_invocation

    return (describe_skill_invocation(content, separator=" ") or "") if skills_loaded_by_scaffold(content) else content


def _build_verbatim_user_section(turns: list[dict[str, Any]], budget_chars: int | None = None) -> str:
    """Compacted region's REAL user messages verbatim, newest-first under a char budget (straddler truncated); "" if none."""
    budget = _LEAN_USER_MESSAGES_BUDGET_CHARS if budget_chars is None else max(0, int(budget_chars))
    from agent.context_compressor import _content_text_for_contains, is_compression_continuation_marker

    collected: list[str] = []
    used = 0
    for msg in reversed(turns):
        if msg.get("role") != "user" or is_compression_continuation_marker(msg):
            continue
        content = _typed_user_text(_content_text_for_contains(msg.get("content")))
        if _synthetic_user_row(content):
            continue
        remaining = budget - used
        if remaining <= 0:
            break
        text = content.strip()
        if len(text) > remaining and remaining <= ELISION_MARKER_MAX_LEN:
            break  # no room for marker + content: a marker-only quote would overshoot the budget
        text = elide(text, min(_LEAN_USER_MESSAGE_MAX_CHARS, remaining))
        collected.append("> " + text.replace("\n", "\n> "))
        used += len(text)
    if not collected:
        return ""
    return (
        "\n\n" + _LEAN_USER_MESSAGES_HEADING + "\n"
        + "\n\n".join(collected)
        + "\n(Every real user message from the compacted region, quoted "
        "verbatim. These are the user's actual words and override any "
        "paraphrase of them above.)"
    )


def _build_recovery_footer(session_id: str, region_len: int) -> str:
    """Deterministic pointer to the compacted region in session history.
    state.db keeps every pre-compaction message; naming the session_search re-access path lets the model
    treat compaction as deferred retrieval, not loss."""
    if not session_id:
        return ""
    return (
        "\n\n" + _LEAN_RECOVERY_HEADING + "\n"
        f"The {region_len} compacted message(s) remain fully preserved in "
        "session history. If you need any detail this summary does not carry "
        "(exact command output, file contents, error text, earlier reasoning), recover it with: "
        f"session_search(query='<keywords>', session_id='{session_id}', "
        "role_filter='user,assistant,tool', detail='full') — "
        "do not guess at lost specifics when you can look them up.\n"
        "Tool results and child session reports are searchable with "
        "session_search(include_tools=true)."
    )


# Anchor ledger: mechanically harvested exact identifiers, no LLM, so needle facts
# (SHAs, ids, error strings) cannot be paraphrased away; also a session_search map.
_LEAN_ANCHOR_HEADING = "## Anchor Index (mechanically extracted, exact)"
_LEAN_ANCHOR_BUDGET_CHARS = 7_000
_ANCHOR_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    ("PRs/issues", re.compile(r"#\d{3,6}\b"), 120),
    ("commits", re.compile(r"\b[0-9a-f]{9,40}\b"), 40),
    ("branches", re.compile(r"\b(?:fix|feat|docs|refactor|chore|salvage|ent)/[A-Za-z0-9._/-]{3,60}"), 40),
    ("files", re.compile(r"\b[\w./-]+/[\w.-]+\.(?:py|ts|tsx|js|rs|md|yaml|yml|json|toml|sh)\b"), 80),
    ("errors", re.compile(r"\b(?:[A-Z][a-zA-Z]*Error|Exception|ENOSPC|EACCES|SIGKILL|Traceback)\b[^\n]{0,90}"), 40),
    ("handles", re.compile(r"@[A-Za-z0-9-]{3,30}\b"), 40),
    ("urls", re.compile(r"https?://[^\s)\"']{10,110}"), 30),
]
_ANCHOR_NOISE = frozenset({
    "@teknium", "@teknium1",  # session owner, in every transcript
})


def _build_anchor_index(turns: list[dict[str, Any]]) -> str:
    """Regex-harvest exact identifiers from the compacted region (LLM-free); per-category caps, most-frequent first."""
    contents = (
        _typed_user_text(m["content"]) if m.get("role") == "user" and isinstance(m.get("content"), str) else m.get("content")
        for m in turns
    )
    text = "\n".join(c for c in contents if isinstance(c, str) and c)
    if not text:
        return ""
    sections: list[str] = []
    used = 0
    for label, pattern, cap in _ANCHOR_PATTERNS:
        counts: dict[str, int] = {}
        last_seen: dict[str, int] = {}
        for n, m in enumerate(pattern.finditer(text)):
            val = m.group(0).strip().rstrip(".,;:")
            if val.lower() in _ANCHOR_NOISE:
                continue
            counts[val] = counts.get(val, 0) + 1
            last_seen[val] = n
        if not counts:
            continue
        ranked = sorted(counts, key=lambda v: (-counts[v], -last_seen[v]))[:cap]
        line = f"{label}: " + ", ".join(f"{v}(x{counts[v]})" if counts[v] > 1 else v for v in ranked)
        if used + len(line) > _LEAN_ANCHOR_BUDGET_CHARS:
            break
        sections.append(line)
        used += len(line)
    if not sections:
        return ""
    return (
        "\n\n" + _LEAN_ANCHOR_HEADING + "\n"
        + "\n".join(sections)
        + "\n(Exact identifiers from the compacted region — use these verbatim, "
        "and as session_search query anchors to recover their full context.)"
    )
