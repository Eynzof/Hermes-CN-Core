"""Skills that change mid-conversation reach the model without a prompt rebuild.

The ``<available_skills>`` index lives in the system prompt, and a conversation keeps those bytes
for its whole life so the provider prefix cache stays warm (#104414). A skill installed, created or
removed after the prompt was built (hub install, ``skill_manage``, the curator, a plugin going
live, a change made by another process) therefore never reached the index the model routes on
until compaction rebuilt the prompt. Every turn compares the index the prompt carries with the
index the session would build now and delivers the difference on the per-turn user-message note
channel, behind the cached prefix (ported from cloudflare/cloudflare-os#267).

Each note states the FULL difference against the prompt, so the prompt plus the newest note is the
complete record of what the model was told. A fresh agent (the gateway builds one per turn) reads that record back
from the transcript once; a long-lived agent (CLI, TUI, Desktop) keeps it on itself. A note is sent
only when the difference changes.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from session_rules.turns import flatten_message_text

logger = logging.getLogger("run_agent")

_NOTE_PREFIX = "[System: The skills available in this conversation changed after its system prompt was built."
_ADDED_HEAD = "Now available (load with skill_view(name) when relevant, like the skills listed in the system prompt):"
_CHANGED_HEAD = "Descriptions updated (re-read before relying on the old summary; load with skill_view(name)):"
_REMOVED_HEAD = "No longer available:"
_ACCURATE_AGAIN = " The skills listed in the system prompt are accurate again; earlier skill-change notes are superseded."
_ROW = "    - "

_BLOCK_RE = re.compile(r"<available_skills>\n?(.*?)</available_skills>", re.DOTALL)
_NAMES_ONLY_RE = re.compile(r"\[names only\]:\s*(.+)$")

# (added rows {name: normalized_row}, removed names, changed rows {name: normalized_row})
_Delta = tuple[dict[str, str], frozenset, dict[str, str]]


def _norm_row(line: str, name: str = "") -> str:
    """Canonical row text: stripped ``- name: desc`` (``""`` for bare ``- name`` / names-only)."""
    text = line.strip() if isinstance(line, str) else ""
    if not text:
        return ""
    if name and text == f"- {name}":
        return ""
    return text


def _row_name(line: str) -> str:
    """Skill name of an index row (``    - name: description`` / ``    - name``). Split on ``": "``:
    plugin skills are qualified (``plugin:skill``), so a bare ``":"`` is part of the name."""
    return line.strip()[2:].split(": ", 1)[0].strip()


def index_entries(prompt: Any) -> dict[str, str]:
    """``{name: index row}`` for every skill in ``prompt``'s ``<available_skills>`` block; names-only
    category rows (focus mode or budget overflow) map to ``""``. ``{}`` without a block."""
    match = _BLOCK_RE.search(prompt) if isinstance(prompt, str) else None
    entries: dict[str, str] = {}
    for line in match.group(1).splitlines() if match else ():
        if line.strip().startswith("- ") and (name := _row_name(line)):
            entries.setdefault(name, line.rstrip())
        elif names_only := _NAMES_ONLY_RE.search(line):
            for name in filter(None, (n.strip() for n in names_only.group(1).split(","))):
                entries.setdefault(name, "")
    return entries


def _row_line(name: str, row: str) -> str:
    text = _norm_row(row, name)
    if text.startswith("- "):
        return _ROW + text[2:]
    return _ROW + (text or name)


def _render(added: dict[str, str], removed: set[str], changed: dict[str, str] | None = None) -> str:
    changed = changed or {}
    if not added and not removed and not changed:
        return f"{_NOTE_PREFIX}{_ACCURATE_AGAIN}]"
    parts = [_NOTE_PREFIX]
    if added:
        # Rows re-indented to _ROW: a one-skill category's row sits at category depth in the index,
        # and _parse reads names back only from _ROW lines.
        parts += [_ADDED_HEAD, *(_row_line(name, added[name]) for name in sorted(added))]
    if changed:
        parts += [_CHANGED_HEAD, *(_row_line(name, changed[name]) for name in sorted(changed))]
    if removed:
        parts.append(f"{_REMOVED_HEAD} {', '.join(sorted(removed))}")
    return "\n".join(parts) + "]"


def _parse(note: str) -> _Delta:
    """Inverse of :func:`_render` for the text that follows ``_NOTE_PREFIX``."""
    lines = note.split("\n")
    added: dict[str, str] = {}
    changed: dict[str, str] = {}
    removed: set[str] = set()
    section = None
    for line in lines[1:]:
        if line == _ADDED_HEAD:
            section = "added"
            continue
        if line == _CHANGED_HEAD:
            section = "changed"
            continue
        if line.startswith(_REMOVED_HEAD):
            tail = line[len(_REMOVED_HEAD):].removesuffix("]")
            removed = {n.strip() for n in tail.split(",") if n.strip()}
            section = None
            continue
        if section in ("added", "changed") and line.startswith(_ROW):
            raw = line.removesuffix("]")
            name = _row_name(raw)
            if name:
                (added if section == "added" else changed)[name] = _norm_row(raw, name)
            continue
        section = None
    return added, frozenset(removed), changed


def _announced(conversation_history: Any) -> _Delta:
    """The difference named by the newest skills note anywhere in the transcript: a note far back
    still describes the current state when nothing changed since it was sent."""
    for msg in reversed(conversation_history or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        sidecar = msg.get("api_content")
        text = (sidecar if isinstance(sidecar, str) else "") + "\n" + flatten_message_text(msg.get("content"))
        if _NOTE_PREFIX in text:
            return _parse(text.rsplit(_NOTE_PREFIX, 1)[1])
    return {}, frozenset(), {}


def _normalized_entries(entries: dict[str, str]) -> dict[str, str]:
    return {name: _norm_row(row, name) for name, row in entries.items()}


def _full_diff(stored: dict[str, str], current: dict[str, str]) -> tuple[dict[str, str], set[str], dict[str, str]]:
    added = {name: row for name, row in current.items() if name not in stored}
    removed = set(stored) - set(current)
    changed = {name: current[name] for name in stored.keys() & current.keys() if stored[name] != current[name]}
    return added, removed, changed


def _model_known(stored: dict[str, str], delta: _Delta) -> dict[str, str]:
    """What the model believes it can load: the prompt's index amended by the told delta."""
    added, removed, changed = delta
    known = dict(stored)
    for name in removed:
        known.pop(name, None)
    known.update(added)
    known.update(changed)
    return known


def stage_skills_index_note(agent: Any, prompt: Any, conversation_history: Any) -> bool:
    """Stage a one-shot note when the skills this session can load differ from ``prompt``'s index
    by something the model has not been told yet. Returns whether it staged.

    A prompt without an index is never compared: it has no baseline (skills tools off, a seeded or
    embedder-supplied prompt), and announcing the whole catalog there would only add noise. MoA and
    codex_app_server turns never stamp the ``api_content`` sidecar, so the note could not be read
    back from the transcript; those modes skip it, like the surface-switch note."""
    if getattr(agent, "provider", None) == "moa" or getattr(agent, "api_mode", None) == "codex_app_server":
        return False
    raw_stored = index_entries(prompt)
    if not raw_stored:
        return False
    try:
        from agent.system_prompt import _skills_prompt
        raw_current = index_entries(_skills_prompt(agent))
    except Exception:
        logger.debug("skills index delta: current index unavailable", exc_info=True)
        return False
    stored = _normalized_entries(raw_stored)
    current = _normalized_entries(raw_current)
    told = getattr(agent, "_skills_index_told", None)
    key = hash(prompt)
    if isinstance(told, tuple) and len(told) >= 2 and told[0] == key and isinstance(told[1], tuple) and len(told[1]) == 3:
        told_delta = told[1]
    else:
        told_delta = _announced(conversation_history)
    # What the model believes it can load: the prompt's index as amended by the newest note. A rebuilt
    # prompt (compaction) that now lists what an earlier note announced needs no further note.
    if _model_known(stored, told_delta) == current:
        added, removed, changed = _full_diff(stored, current)
        agent._skills_index_told = (key, (added, frozenset(removed), changed))
        return False
    added, removed, changed = _full_diff(stored, current)
    agent._skills_index_told = (key, (added, frozenset(removed), changed))
    agent._skills_index_note = _render(added, removed, changed)
    logger.info(
        "Session %s: skills changed (+%d/~%d/-%d) since the system prompt was built; delivering the "
        "change as a turn note (prefix cache preserved).",
        getattr(agent, "session_id", None), len(added), len(changed), len(removed),
    )
    return True
