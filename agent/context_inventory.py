"""Itemised context window for ``session.context_inventory``. [CN-fork] P-151

``agent.context_breakdown`` answers "how much per category". This module answers "which item, and what exactly did
the model get": every skill row, toolset, MCP server, memory and project file with its token estimate, plus the
injected text of one item on request (credentials masked). Items are cut out of the prompt the session really
sends (``_cached_system_prompt``), never a fresh render of today's config, so a skill switched off mid-conversation
is still listed while its row is still in the window. Text no rule recognises stays visible as ``prompt:other``.

Token figures are the chars/4 estimate of ``estimate_tokens_rough``; only the overall occupancy can be
provider-measured. Labels are the client's job: items carry stable ids and raw names.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent.context_breakdown import _skills_block, context_occupancy
from agent.model_metadata import estimate_messages_tokens_rough, estimate_tokens_rough

GROUP_IDS = ("conversation", "system_prompt", "tools", "mcp", "skills", "memory")
_PROJECT_HEADER = "# Project Context\n\n"
_SKILLS_HEADER = "## Skills\nBefore replying, scan the skills below."
_SKILLS_FOOTER = "Only proceed without loading a skill if genuinely none are relevant to the task."
_MEMORY_RULE = "═" * 46
_JOIN_MARK = "\x00"  # stands where a recognised piece was taken out


@dataclass
class _Item:
    group: str
    id: str
    kind: str
    name: str
    tokens: int
    text: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def row(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "name": self.name, "tokens": self.tokens,
                "chars": len(self.text), "has_text": bool(self.text), **self.extra}


class _Carver:
    """Takes known pieces out of the prompt; whatever is left at the end has no known owner."""

    def __init__(self, prompt: str):
        self.rest = prompt

    def take(self, piece: str | None) -> str:
        """*piece* when the prompt holds it verbatim, else ""."""
        piece = (piece or "").strip()
        if not piece or piece not in self.rest:
            return ""
        self.rest = self.rest.replace(piece, _JOIN_MARK, 1)
        return piece

    def take_from(self, header: str, footer: str = "") -> str:
        """The block that starts at *header*, up to and including *footer*, else up to the next known piece."""
        start = self.rest.find(header)
        if start < 0:
            return ""
        end = self.rest.find(footer, start) if footer else -1
        end = end + len(footer) if end >= 0 else self.rest.find(_JOIN_MARK, start)
        return self.take(self.rest[start:end if end >= 0 else len(self.rest)])

    def leftover(self) -> str:
        return "\n\n".join(part.strip() for part in self.rest.split(_JOIN_MARK) if part.strip())


def _prompt_pieces(agent: Any) -> list[tuple[str, str | None]]:
    """``(item name, text)`` of the fixed system-prompt blocks, rendered by the same helpers the prompt uses."""
    from agent import system_prompt as sp
    pieces: list[tuple[str, str | None]] = [
        ("help", sp.HERMES_AGENT_HELP_GUIDANCE), ("help", sp.HERMES_AGENT_HELP_GUIDANCE_NO_SKILLS)]
    pieces += [("guidance", text) for text in sp._guidance_parts(agent)]
    pieces += [("auto_load", text) for text in sp._auto_load_parts(agent)]
    prefix, workspace, trailing = sp._coding_parts(agent)
    pieces += [("coding", text) for text in (*prefix, *trailing)]
    pieces += [("workspace", text) for text in workspace]
    pieces += [("surface", text) for text in sp._post_workspace_parts(agent)]
    pieces += [("plugins", text) for text in sp._plugin_section_blocks(
        sp._frozen_plugin_prompt_sections(agent), "after_memory")]
    pieces.append(("runtime", sp._active_profile_line(agent)))
    return pieces


def _session_prompt(agent: Any) -> str:
    """The prompt this session sends; before the first turn, the one it is about to send."""
    cached = getattr(agent, "_cached_system_prompt", None)
    if isinstance(cached, str) and cached:
        return cached
    from agent.system_prompt import build_system_prompt_parts
    parts = build_system_prompt_parts(agent)
    return "\n\n".join(part for part in (parts["stable"], parts["context"], parts["volatile"]) if part)


def _file_items(block: str, sources: Sequence[dict[str, Any]]) -> list[_Item]:
    """The ``# Project Context`` block split per file at the ``## <label>`` headings of the files that loaded."""
    marks = []
    for source in sources:
        at = block.find(f"## {source['label']}\n")
        if at >= 0 and source.get("loaded"):
            marks.append((at, source))
    marks.sort(key=lambda mark: mark[0])
    if not marks:
        return [_Item("memory", "file:project", "project_file", "", estimate_tokens_rough(block), block)]
    items = []
    for index, (_at, source) in enumerate(marks):
        # The first file carries the block's own heading, so the parts still add up to the block.
        start = 0 if index == 0 else marks[index][0]
        text = block[start:marks[index + 1][0] if index + 1 < len(marks) else len(block)].strip()
        items.append(_Item("memory", f"file:{source['path']}", "project_file", source["label"],
                           estimate_tokens_rough(text), text,
                           {"path": source["path"], "status": source.get("status")}))
    return items


def _skill_items(section: str) -> list[_Item]:
    from hermes_cli.prompt_size import _NAMES_ONLY_LINE_RE, _compute_skills_breakdown
    block = _skills_block(section)
    if not block:
        return []
    lines: dict[str, str] = {}
    category, categories = "", {}
    for line in block.splitlines():
        row = line.strip()
        if row.startswith("- "):
            name = row[2:].partition(": ")[0].strip()
            lines[name], categories[name] = row, category if line.startswith("    ") else name
        elif (compact_match := _NAMES_ONLY_LINE_RE.match(line)) is not None:
            head = line.split("[names only]:", 1)[0].strip()
            row_cat = head or category
            for name in (n.strip() for n in compact_match.group("names").split(",") if n.strip()):
                categories.setdefault(name, row_cat)
        elif line.startswith("  ") and row.endswith(":"):
            category = row[:-1]
    items = []
    for entry in _compute_skills_breakdown(block):
        name, text = entry["name"], lines.get(entry["name"], entry["name"])
        md_bytes = entry.get("skill_md_bytes")
        items.append(_Item("skills", f"skill:{name}", "skill", name,
                           estimate_tokens_rough(text) if name in lines else (entry["index_line_bytes"] + 3) // 4, text,
                           {"category": categories.get(name) or None,
                            "on_demand_tokens": None if md_bytes is None else (md_bytes + 3) // 4}))
    # Headings, tags and the "how to use skills" text: what stays while any skill is listed.
    guide = max(0, estimate_tokens_rough(section) - sum(item.tokens for item in items))
    items.append(_Item("skills", "skills:guide", "skills_guide", "", guide, section.replace(block, "").strip()))
    return items


def _prompt_items(prompt: str, agent: Any = None) -> list[_Item]:
    """Items of the system prompt. Without an agent only the self-delimiting blocks can be told apart."""
    carver, pieces, items = _Carver(prompt), {}, []

    def keep(group: str, item_id: str, kind: str, name: str, text: str, **extra: Any) -> None:
        if text:
            items.append(_Item(group, item_id, kind, name, estimate_tokens_rough(text), text, extra))

    soul, sources = False, []
    if agent is not None:
        from agent import system_prompt as sp
        from agent.context_file_sources import context_file_sources_for_agent
        window = getattr(getattr(agent, "context_compressor", None), "context_length", None)
        window = window if isinstance(window, int) and window > 0 else None
        identity, soul = sp._identity_parts(agent, window)
        sources = context_file_sources_for_agent(agent)
        soul_path = next((source["path"] for source in sources if source["label"] == "SOUL.md"), None)
        if soul:
            keep("memory", "soul", "soul", "SOUL.md", carver.take(identity[0]), path=soul_path)
        else:
            pieces["identity"] = [carver.take(identity[0])]
        store = getattr(agent, "_memory_store", None)
        if store is not None:
            for enabled, kind, name in ((agent._memory_enabled, "memory", "MEMORY.md"),
                                        (agent._user_profile_enabled, "user", "USER.md")):
                if enabled:
                    keep("memory", kind, kind, name, carver.take(store.format_for_system_prompt(kind)))
        for name, text in _prompt_pieces(agent):
            if taken := carver.take(text):
                pieces.setdefault(name, []).append(taken)
        for text in sp._memory_parts(agent):  # what is left of it: the external provider's block
            providers = getattr(getattr(agent, "_memory_manager", None), "providers", None) or []
            provider = next((p.name for p in providers if p.name != "builtin"), "")
            keep("memory", "external_memory", "external_memory", provider, carver.take(text))
        keep_files = carver.take_from(_PROJECT_HEADER)
        if keep_files:
            items.extend(_file_items(keep_files, [s for s in sources if s["label"] != "SOUL.md" or not soul]))
    items.extend(_skill_items(carver.take_from(_SKILLS_HEADER, _SKILLS_FOOTER) or carver.take(_skills_block(carver.rest))))
    have = {item.id for item in items}
    from tools.memory_tool_store import MEMORY_BLOCK_HEADERS
    # A resumed session's stored prompt can hold an older snapshot than the store just loaded.
    for kind, name in (("user", "USER.md"), ("memory", "MEMORY.md")):
        if kind not in have and agent is not None:
            keep("memory", kind, kind, name, carver.take_from(f"{_MEMORY_RULE}\n{MEMORY_BLOCK_HEADERS[kind]}"))
    for header, end in (("Conversation started: ", "\n\n"),
                        ("# Hermes runtime environment\n", "<!-- End Hermes runtime environment -->")):
        if text := carver.take_from(header, end):
            pieces.setdefault("runtime", []).append(text)
    for name, texts in pieces.items():
        keep("system_prompt", f"prompt:{name}", "prompt_section", name, "\n\n".join(t for t in texts if t))
    keep("system_prompt", "prompt:other", "prompt_section", "other", carver.leftover())
    return items


def _tool_name(tool: Any) -> str:
    function = tool.get("function") if isinstance(tool, dict) else None
    return str((function if isinstance(function, dict) else tool).get("name") or "")


def _tool_items(tools: Iterable[dict], *, deferred: bool = False) -> list[_Item]:
    """One item per toolset / MCP server, its tools nested largest-first."""
    from tools.registry import registry
    from tools.tool_search_catalog import BRIDGE_TOOL_NAMES
    owner = registry.get_tool_to_toolset_map()
    grouped: dict[str, list[tuple[str, int, str]]] = {}
    for tool in tools:
        name = _tool_name(tool)
        toolset = "tool_search" if name in BRIDGE_TOOL_NAMES else owner.get(name) or (
            "mcp-" if name.startswith("mcp_") else "other")
        text = json.dumps(tool, ensure_ascii=False)
        grouped.setdefault(toolset, []).append((name, estimate_tokens_rough(text), text))
    items = []
    prefix = "deferred:" if deferred else ""
    for toolset, rows in grouped.items():
        mcp = toolset.startswith("mcp-")
        kind = "mcp_server" if mcp else "tool_bridge" if toolset == "tool_search" else "toolset"
        name = toolset.removeprefix("mcp-") if mcp else toolset
        rows.sort(key=lambda row: (-row[1], row[0]))
        items.append(_Item(
            "mcp" if mcp else "tools", f"{prefix}{kind}:{name}", kind, name, sum(row[1] for row in rows),
            "\n".join(row[2] for row in rows),
            {"tools": [{"id": f"{prefix}tool:{tool}", "name": tool, "tokens": tokens} for tool, tokens, _t in rows]}))
    return items


def _deferred_tools(agent: Any) -> list[dict]:
    """Definitions the session can reach through tool_search but does not carry in the window."""
    from tools.schemas import get_tool_definitions
    loaded = {_tool_name(tool) for tool in getattr(agent, "tools", None) or []}
    if "tool_search" not in loaded:
        return []
    everything = get_tool_definitions(
        enabled_toolsets=getattr(agent, "enabled_toolsets", None),
        disabled_toolsets=getattr(agent, "disabled_toolsets", None), quiet_mode=True, skip_tool_search_assembly=True)
    return [tool for tool in everything or [] if _tool_name(tool) not in loaded]


def _conversation_items(messages: Sequence[dict]) -> list[_Item]:
    """Messages by origin; tool results per tool, since those are what usually fills a window."""
    from session_rules.turns import is_compaction_summary_message
    call_names = {call.get("id"): (call.get("function") or {}).get("name")
                  for message in messages for call in message.get("tool_calls") or () if isinstance(call, dict)}
    totals: dict[tuple[str, str], list[int]] = {}
    for message in messages:
        role = str(message.get("role") or "")
        if is_compaction_summary_message(message):
            key = ("summary", "")
        elif role == "tool":
            key = ("tool_result", str(message.get("name") or message.get("tool_name")
                                      or call_names.get(message.get("tool_call_id")) or ""))
        else:
            key = (role if role in ("user", "assistant") else "other_message", "")
        row = totals.setdefault(key, [0, 0])
        row[0] += estimate_messages_tokens_rough([message], charge_stale_thinking=False)
        row[1] += 1
    return [_Item("conversation", f"message:{kind}:{name}".rstrip(":"), kind, name, tokens, extra={"count": count})
            for (kind, name), (tokens, count) in totals.items()]


def _last_compaction_at(agent: Any, messages: Sequence[dict]) -> float | None:
    """Unix time of the last compaction: this process's own, else the stored summary's; None when unknown."""
    from session_rules.turns import is_compaction_summary_message
    seen = getattr(getattr(agent, "context_compressor", None), "last_compacted_at", None)
    stamps = [seen] + [message.get("timestamp") for message in messages if is_compaction_summary_message(message)]
    known = [float(stamp) for stamp in stamps if isinstance(stamp, (int, float)) and stamp > 0]
    return max(known) if known else None


def _compression(agent: Any, messages: Sequence[dict]) -> dict[str, Any] | None:
    from agent.context_compressor import _SMALL_CTX_THRESHOLD_PERCENT, _SMALL_CTX_WINDOW_LIMIT
    compressor = getattr(agent, "context_compressor", None)
    window = getattr(compressor, "context_length", None)
    threshold = getattr(compressor, "threshold_tokens", None)
    if not isinstance(window, int) or not isinstance(threshold, int) or window <= 0 or threshold <= 0:
        return None
    return {
        "enabled": bool(getattr(agent, "compression_enabled", True)),
        "threshold_tokens": min(threshold, window),
        "min_threshold_percent": round(_SMALL_CTX_THRESHOLD_PERCENT * 100) if window < _SMALL_CTX_WINDOW_LIMIT else 0,
        "count": int(getattr(compressor, "compression_count", 0) or 0),
        "last_at": _last_compaction_at(agent, messages),
    }


def _groups(items: Iterable[_Item]) -> list[dict[str, Any]]:
    rows: dict[str, list[_Item]] = {group: [] for group in GROUP_IDS}
    for item in items:
        rows[item.group].append(item)
    return [{"id": group, "tokens": sum(item.tokens for item in found),
             "items": [item.row() for item in sorted(found, key=lambda item: (-item.tokens, item.id))]}
            for group, found in rows.items()]


def _payload(items: list[_Item], deferred: list[_Item], **fields: Any) -> dict[str, Any]:
    groups = _groups(items)
    return {"status": "ready", "groups": groups, "estimated_total": sum(group["tokens"] for group in groups),
            "deferred": [item.row() for item in sorted(deferred, key=lambda item: (-item.tokens, item.id))], **fields}


def compute_context_inventory(agent: Any, messages: Sequence[dict] | None = None) -> dict[str, Any]:
    """The itemised window of one live agent."""
    messages = list(messages or [])
    items = [*_conversation_items(messages), *_prompt_items(_session_prompt(agent), agent),
             *_tool_items(getattr(agent, "tools", None) or [])]
    payload = _payload(items, _tool_items(_deferred_tools(agent), deferred=True),
                       model=getattr(agent, "model", "") or "", compression=_compression(agent, messages))
    return {**payload, **context_occupancy(agent, messages, payload["estimated_total"])}


def stored_context_inventory(system_prompt: str, tools: Sequence[dict], messages: Sequence[dict]) -> dict[str, Any]:
    """The same from a session's frozen prompt and tools pin, for a session no agent holds right now."""
    return _payload([*_conversation_items(messages), *_prompt_items(system_prompt), *_tool_items(tools)], [])


def _masked(item_id: str, text: str) -> dict[str, Any]:
    from agent.redact import redact_sensitive_text
    shown = redact_sensitive_text(text, force=True, redact_url_credentials=True)
    return {"id": item_id, "text": shown, "masked": shown != text}


def _skill_file(name: str) -> str | None:
    from hermes_cli.prompt_size import _skill_md_paths_by_name
    path = _skill_md_paths_by_name().get(name)
    try:
        return path.read_text(encoding="utf-8-sig") if path is not None else None
    except (OSError, UnicodeDecodeError):
        return None


def inventory_item_text(item_id: str, *, prompt: Callable[[], str], agent: Any = None,
                        tools: Sequence[dict] = ()) -> dict[str, Any] | None:
    """What the model got for *item_id*, credentials masked; None when the window holds no such item.
    ``skill_file:<name>`` is the full SKILL.md, which is NOT in the window until the model opens the skill."""
    kind, _, name = item_id.partition(":")
    if kind == "skill_file":
        text = _skill_file(name)
        return None if text is None else _masked(item_id, text)
    deferred = kind == "deferred"
    if deferred:
        tools = _deferred_tools(agent) if agent is not None else ()
        kind, _, name = name.partition(":")
    if kind == "tool":
        found = next((tool for tool in tools if _tool_name(tool) == name), None)
        return None if found is None else _masked(item_id, json.dumps(found, ensure_ascii=False, indent=2))
    items = _tool_items(tools, deferred=deferred) if kind in ("toolset", "mcp_server", "tool_bridge") else (
        _prompt_items(prompt(), agent))
    text = next((item.text for item in items if item.id == item_id), "")
    return _masked(item_id, text) if text else None


def agent_item_text(agent: Any, item_id: str) -> dict[str, Any] | None:
    return inventory_item_text(item_id, prompt=lambda: _session_prompt(agent), agent=agent,
                               tools=getattr(agent, "tools", None) or [])
