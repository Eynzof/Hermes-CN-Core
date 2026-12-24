"""Deferred-tool catalog for tool search: BM25 retrieval over deferrable tool
defs plus the budgeted, byte-stable catalog listing embedded in the bridge."""

from __future__ import annotations

import functools
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import snowballstemmer

# Reserved bridge names: a user/plugin/MCP tool may not take them (registry override
# protection rejects such registrations).
TOOL_SEARCH_NAME = "tool_search"
TOOL_DESCRIBE_NAME = "tool_describe"
TOOL_CALL_NAME = "tool_call"
BRIDGE_TOOL_NAMES = frozenset({TOOL_SEARCH_NAME, TOOL_DESCRIBE_NAME, TOOL_CALL_NAME})
# Chars-per-token rule of thumb; 4.0 slightly underestimates (fewer false activations).
CHARS_PER_TOKEN = 4.0


@dataclass
class CatalogEntry:
    """One deferrable tool, in a form the bridge tools can search and serve."""

    name: str
    description: str
    schema: dict[str, Any]  # the full {"type":"function", "function": {...}} entry
    source: str  # "mcp" | "plugin" | "other"
    source_name: str  # toolset name, e.g. "mcp-github" or "kanban"
    _tokens: list[str] = field(default_factory=list)  # pre-tokenized for BM25


_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_EXACT_SEP_RE = re.compile(r"[\s\-_./:]+")
_thread_local = threading.local()


@functools.lru_cache(maxsize=16384)
def _stem(token: str) -> str:
    """Stem one token, memoized across stateless catalog rebuilds. Snowball stemmers carry
    mutable parsing state and bridge dispatch runs on parallel tool-call threads, so the
    stemmer is one-per-thread, created lazily."""
    if getattr(_thread_local, "stemmer", None) is None:
        _thread_local.stemmer = snowballstemmer.stemmer("english")
    return _thread_local.stemmer.stemWord(token)


def _tokenize(text: str) -> list[str]:
    """Lowercase tokens shared by index and query paths: ASCII words are camelCase-split
    and Snowball-stemmed (English); CJK runs become bigrams (single characters kept) so
    Chinese queries hit mixed Chinese/English descriptions."""
    if not text:
        return []
    tokens: list[str] = []
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    for raw in _TOKEN_RE.findall(text):
        for part in _CAMEL_RE.split(raw):
            if part:
                tokens.append(_stem(part.lower()))
    return tokens


def _fn(td: dict[str, Any]) -> dict[str, Any]:
    """The ``function`` block of a tool-def (``{}`` when absent/None)."""
    return td.get("function") or {}


def _registry_entry(name: str) -> Any:
    """Registry entry for ``name``; None when unregistered OR the registry raises (lookup
    failures must never fail a bridge call). Lazy import: tests patch the registry."""
    try:
        from tools.registry import registry
        return registry.get_entry(name)
    except Exception:
        return None


def _registry_toolset(name: str) -> Optional[str]:
    """Toolset of a registered tool; None when unregistered or malformed (no str toolset)."""
    toolset = getattr(_registry_entry(name), "toolset", None)
    return toolset if isinstance(toolset, str) else None


def _param_search_text(params: Any) -> str:
    """Descriptions + first 12 enum values of top-level parameters (kimi's
    _extract_param_text): a query naming an enum value or a parameter's wording reaches
    the tool even when the description omits it."""
    props = params.get("properties") if isinstance(params, dict) else None
    if not isinstance(props, dict):
        return ""
    parts: list[str] = []
    for spec in props.values():
        if not isinstance(spec, dict):
            continue
        desc = spec.get("description")
        if isinstance(desc, str) and desc:
            parts.append(desc)
        enum = spec.get("enum")
        if isinstance(enum, list):
            parts.extend(str(v) for v in enum[:12]
                         if isinstance(v, (str, int, float)) and not isinstance(v, bool))
    return " ".join(parts)


def _entry_search_text(td: dict[str, Any], source_label: str = "") -> str:
    """Search-text blob: split name words + source label + description + top-level parameter
    names, parameter descriptions and enum values. The ``mcp__`` prefix is dropped — it
    is in every MCP document, so its IDF is ~0. The source label lets a service-name query
    ("linear") reach a tool whose own name omits the vendor."""
    fn = _fn(td)
    name = fn.get("name", "")
    name = name.removeprefix("mcp__")
    name_words = re.sub(r"[_.:-]", " ", name)
    extra = source_label if source_label and source_label not in name_words.split() else ""
    params = fn.get("parameters") or {}
    properties = params.get("properties") if isinstance(params, dict) else None
    param_names = " ".join(properties.keys()) if isinstance(properties, dict) else ""
    return (f"{name_words} {extra} {fn.get('description', '') or ''} "
            f"{param_names} {_param_search_text(params)}")


def normalize_exact_name(name: str) -> str:
    """Fold case, separators and camelCase for exact-name lookup: ``Todo_List``,
    ``TODO-LIST``, ``todo list`` and ``todoList`` all normalize to ``todo_list``."""
    text = _CAMEL_RE.sub("_", str(name or "").strip())
    return _EXACT_SEP_RE.sub("_", text).strip("_").lower()


def _bare_mcp_name(name: str) -> str:
    return name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name


def find_exact_entry(catalog: list[CatalogEntry], query: str,
                     ) -> tuple[Optional[CatalogEntry], list[CatalogEntry]]:
    """Resolve ``query`` to one catalog entry by normalized name. Returns ``(entry, hits)``;
    entry is None when unmatched or ambiguous (bare MCP suffix shared by >1 tool never
    resolves — exact lookup must not guess)."""
    norm = normalize_exact_name(query)
    if not norm:
        return None, []
    full = [e for e in catalog if normalize_exact_name(e.name) == norm]
    if len(full) == 1:
        return full[0], full
    if len(full) > 1:
        return None, full
    bare = [e for e in catalog
            if e.name.startswith("mcp__") and normalize_exact_name(_bare_mcp_name(e.name)) == norm]
    if len(bare) == 1:
        return bare[0], bare
    return None, bare


def _classify_source(name: str) -> tuple[str, str]:
    """Return (source_kind, source_name) for a registered tool name."""
    toolset = _registry_toolset(name)
    if toolset is None:
        return ("other", "")
    return ("mcp" if toolset.startswith("mcp-") else "plugin", toolset)


def build_catalog(tool_defs: list[dict[str, Any]]) -> list[CatalogEntry]:
    """Build the deferred-tool catalog from the deferrable subset of tool-defs."""
    catalog: list[CatalogEntry] = []
    for td in tool_defs:
        fn = _fn(td)
        name = fn.get("name", "")
        if not name:
            continue
        source, source_name = _classify_source(name)
        # Index the human-facing label ("linear", not "mcp-linear").
        source_label = _listing_group_label(source_name) if source_name else ""
        catalog.append(CatalogEntry(
            name=name, description=fn.get("description", "") or "", schema=td, source=source,
            source_name=source_name, _tokens=_tokenize(_entry_search_text(td, source_label))))
    return catalog


def _bm25_score(query_tokens: list[str], doc_tokens: list[str], doc_lengths: list[int],
                avg_dl: float, doc_freq: dict[str, int], n_docs: int, k1: float = 1.5,
                b: float = 0.75) -> float:
    """Standard BM25 for one query against one document (inlined; the catalog is bounded —
    typically < 500 tools — so a dependency is not worth it)."""
    score = 0.0
    dl = len(doc_tokens)
    doc_tf = Counter(doc_tokens)
    for q in query_tokens:
        df, tf = doc_freq.get(q, 0), doc_tf.get(q, 0)
        if df and tf:
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / max(avg_dl, 1.0)))
    return score


_CorpusStats = tuple[list[int], float, dict[str, int], int]  # doc_lengths, avg_dl, df, n_docs


def _corpus_stats(catalog: list[CatalogEntry]) -> _CorpusStats:
    """Compute the BM25 statistics shared by every query over a catalog."""
    doc_lengths = [len(entry._tokens) for entry in catalog]
    avg_dl = sum(doc_lengths) / max(len(doc_lengths), 1)
    doc_freq = Counter(tok for entry in catalog for tok in set(entry._tokens))
    return doc_lengths, avg_dl, dict(doc_freq), len(catalog)


def _gate_token(query_tokens: list[str], doc_freq: dict[str, int], n_docs: int) -> str:
    """The query token with the highest IDF: the word that names the intent. ``send``,
    ``read``, ``create`` sit in dozens of tool documents and separate nothing; ``gmail``,
    ``github``, ``incident`` sit in a few and separate everything. A document without this
    token answered a different question, however many common tokens it shares."""
    def _idf(token: str) -> float:
        df = doc_freq.get(token, 0)
        return math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
    return max(query_tokens, key=_idf)


# Relevance floor. The rarest-token gate stops queries whose intent word no tool carries; it
# does not stop a long hunt whose every word exists SOMEWHERE in the catalog while no single
# tool carries more than one of them (observed: "run shell command execute code python" -> a
# workflow-rerun tool sharing only "run"; the model read "results exist" as "it is in here"
# and re-searched 216 times). A document must also match MIN_QUERY_TERM_COVERAGE of the
# query's ANSWERABLE terms (present in at least one document) before it is offered. Coverage
# only engages from MIN_ANSWERABLE_TERMS_FOR_COVERAGE terms up: short queries ("list issues")
# legitimately differ from a tool by a word, and are where a coverage rule costs real recall.
MIN_QUERY_TERM_COVERAGE = 0.5
MIN_ANSWERABLE_TERMS_FOR_COVERAGE = 4


def _required_term_coverage(answerable_term_count: int) -> int:
    """How many of a query's ANSWERABLE unique terms a document must match to be offered:
    one below the engagement floor, else at least half, rounded up."""
    if answerable_term_count < MIN_ANSWERABLE_TERMS_FOR_COVERAGE:
        return 1
    return math.ceil(answerable_term_count * MIN_QUERY_TERM_COVERAGE)


def search_catalog(catalog: list[CatalogEntry], query: str, limit: int = 5, *,
                   corpus_stats: Optional[_CorpusStats] = None) -> list[CatalogEntry]:
    """Top-``limit`` catalog entries for ``query`` by BM25 (exact name match ranks first).

    Admission is by the query's rarest token (:func:`_gate_token`), not by ``score > 0``:
    BM25 is additive over the tokens a document shares with the query, so on a large catalog
    ``score > 0`` admits one-token matches and fills every slot with them (measured: "send
    gmail email" returned 5 incident tools that only shared ``email``). A token no document
    carries admits nothing; the caller's empty-group hint tells the model to retry without it.
    Long queries additionally need :func:`_required_term_coverage` of their answerable terms."""
    query_tokens = _tokenize(query) if catalog and limit > 0 else []
    if not query_tokens:
        return []
    corpus_stats = corpus_stats or _corpus_stats(catalog)
    doc_freq = corpus_stats[2]
    gate = _gate_token(query_tokens, doc_freq, corpus_stats[3])
    answerable = {t for t in query_tokens if doc_freq.get(t, 0) > 0}
    required_terms = _required_term_coverage(len(answerable))
    query_norm = normalize_exact_name(query)

    def _is_exact(entry: CatalogEntry) -> bool:
        return bool(query_norm) and normalize_exact_name(entry.name) == query_norm

    def _admitted(entry: CatalogEntry) -> bool:
        """Carries the intent word AND enough of the answerable terms (exact name is exempt)."""
        if _is_exact(entry):
            return True
        tokens = set(entry._tokens)
        return gate in tokens and sum(1 for t in answerable if t in tokens) >= required_terms

    scored = [
        (float("inf") if _is_exact(entry)
         else _bm25_score(query_tokens, entry._tokens, *corpus_stats), entry)
        for entry in catalog if _admitted(entry)]
    scored.sort(key=lambda x: x[0], reverse=True)
    return [e for _, e in scored[:limit]]


# Sentence end: ., !, ? followed by whitespace/EOS, not inside e.g./i.e./etc.
_SENTENCE_END_RE = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)[.!?](?=\s|$)")


# A catalog line is its tool's first sentence: built-in tools keep that sentence within this cap
# and lead with the key capability (tests/tools/test_tool_search.py pins it), so no line clips.
CATALOG_SUMMARY_MAX_CHARS = 80


def _short_desc(description: str, max_chars: int = CATALOG_SUMMARY_MAX_CHARS) -> str:
    """First sentence of a tool description, clipped to ``max_chars`` on a word boundary.
    ``e.g.``/``i.e.``/``etc.`` do not end a sentence; whitespace normalization and the regex
    search stay linear-time on hostile input."""
    text = " ".join((description or "").split())
    m = _SENTENCE_END_RE.search(text)
    text = text[:m.end()] if m else text
    if len(text) <= max_chars:
        return text
    clipped = text[:max_chars]
    clipped = clipped.rsplit(" ", 1)[0] if " " in clipped else clipped
    return clipped.rstrip(",;: ") + "…"


def _listing_group_label(source_name: str) -> str:
    """Human-facing group heading for a toolset, e.g. ``mcp-github`` -> ``github``."""
    label = source_name or "other"
    return label.removeprefix("mcp-")


_TYPE_NAMES = {
    "string": "str", "integer": "int", "number": "float", "boolean": "bool",
    "array": "list", "object": "dict", "null": "None",
}


def _compact_schema_type(spec: Any) -> str:
    if not isinstance(spec, dict):
        return "any"
    for union_key in ("anyOf", "oneOf"):
        if isinstance(spec.get(union_key), list):
            types = []
            for item in spec[union_key]:
                rendered = _compact_schema_type(item)
                if rendered not in types:
                    types.append(rendered)
            if types:
                return " | ".join(types)
    typ = spec.get("type")
    if isinstance(typ, list):
        return " | ".join(_TYPE_NAMES.get(str(t), "any") for t in typ) or "any"
    if typ == "array":
        items = spec.get("items")
        return f"list[{_compact_schema_type(items) if isinstance(items, dict) else 'any'}]"
    if isinstance(typ, str):
        return _TYPE_NAMES.get(typ, "any")
    if spec.get("enum"):
        return "str"
    return "any"


def compact_tool_signature(tool_def: dict[str, Any], *, max_desc_chars: int = 120) -> str:
    """One-line ``name(param: type, optional?: type) — description`` for eager-mode notes."""
    fn = _fn(tool_def)
    name = str(fn.get("name") or "")
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = {str(r) for r in (params.get("required") or []) if isinstance(r, str)}
    rendered = []
    for pname, spec in props.items():
        optional = "" if pname in required else "?"
        rendered.append(f"{pname}{optional}: {_compact_schema_type(spec)}")
    sig = f"{name}({', '.join(rendered)})"
    desc = _short_desc(str(fn.get("description") or ""), max_chars=max_desc_chars)
    return f"{sig} — {desc}" if desc else sig


def hidden_declared_sources() -> list[dict[str, Any]]:
    """Return deterministic summaries for declared MCP servers hidden by their check."""
    from hermes_platform import declaration
    from tools.mcp_liveness import unavailable_details
    from tools.registry import registry

    grouped: dict[str, list[Any]] = {}
    for entry in registry.get_all_entries():
        if entry.toolset.startswith("mcp-"):
            grouped.setdefault(entry.toolset[4:], []).append(entry)
    rows: list[dict[str, Any]] = []
    for server_name in sorted(grouped):
        if declaration.lookup(server_name) is None:
            continue
        entries = grouped[server_name]
        if any(entry.check_fn is None or bool(entry.check_fn()) for entry in entries):
            continue
        details = unavailable_details(server_name)
        if details is None:
            continue
        _decl, _current, sentence = details
        rows.append({"name": server_name, "tool_count": len(entries), "unavailable": sentence})
    return rows


def _is_builtin_tool_name(name: str) -> bool:
    """Builtin (non-MCP, non-plugin) tool: static core list or a ``tools.*`` handler."""
    try:
        from tools.tool_search_policy import core_tool_names
        if name in core_tool_names():
            return True
    except Exception:  # health: allow BLE001, S110 -- core list unavailable; the handler-module check below still decides
        pass
    entry = _registry_entry(name)
    module = getattr(getattr(entry, "handler", None), "__module__", "") or ""
    return module.startswith("tools.")


def build_catalog_listing_with_form(
    deferrable: list[dict[str, Any]], *, max_tokens: int = 2000,
    compact: bool = False, include_describe: bool = True) -> tuple[Optional[str], str]:
    """Render the deferred-catalog manifest: ``- name: short desc`` lines grouped per source.
    Returns ``(text, form)``; form is ``"full"``, ``"names"``, ``"mixed"`` (oversized servers
    collapsed to a name + count line), ``"groups"`` (every server summarized) or ``"none"``
    (over budget even summarized -> text is None). Ordering is deterministic (sorted groups
    and tools) so the block is byte-stable — the request prefix stays cacheable. Degradation
    is PER SERVER, largest first: one huge server must not cost a small one its listing.

    Builtin second-class tools are the discovery channel (their names must always reach the
    model), so they form a group that degrades full -> names and is NEVER collapsed into a
    count; only MCP/plugin/extension groups are summarized under budget pressure."""
    builtin: list[tuple[str, str]] = []
    groups: dict[str, list[tuple[str, str]]] = {}
    for td in deferrable:
        fn = _fn(td)
        name = fn.get("name", "")
        if not name:
            continue
        item = (name, _short_desc(fn.get("description", "")))
        if _is_builtin_tool_name(name):
            builtin.append(item)
        else:
            # _classify_source gives ("other", "") when unregistered; the label of "" is "other".
            label = _listing_group_label(_classify_source(name)[1])
            groups.setdefault(label, []).append(item)
    unavailable = hidden_declared_sources()
    if not builtin and not groups and not unavailable:
        return None, "none"
    builtin_sorted = sorted(builtin)

    def render_builtin(mode: str) -> Optional[str]:
        if not builtin_sorted:
            return None
        if mode == "full":
            lines = [f"- {name}: {desc}" if desc else f"- {name}" for name, desc in builtin_sorted]
            if len(lines) == 1:
                return lines[0]
            return "\n".join([f"Builtin tools ({len(lines)}):", *lines])
        names = ", ".join(name for name, _ in builtin_sorted)
        if len(builtin_sorted) == 1:
            return f"- {names}"
        return "\n".join([f"Builtin tools ({len(builtin_sorted)}):", names])

    def render_group(label: str, mode: str) -> str:
        """Render one server's block. mode: 'full' | 'names' | 'summary'."""
        tools = sorted(groups[label])
        if mode == "summary":
            return (f"{label} ({len(tools)} tools — names not listed; "
                    f"discover via `{TOOL_SEARCH_NAME}`)")
        if mode == "full":
            lines = [f"- {name}: {desc}" if desc else f"- {name}" for name, desc in tools]
        else:
            lines = [", ".join(name for name, _ in tools)] if len(tools) > 1 else [f"- {tools[0][0]}"]
        # A one-tool group's "<label> tools (1):" heading says nothing its single line does not.
        return "\n".join(lines if len(tools) == 1 else [f"{label} tools ({len(tools)}):", *lines])

    if compact or not include_describe:
        header = f"Deferred tools (schemas: `{TOOL_SEARCH_NAME}` names=[...]; invoke: `{TOOL_CALL_NAME}`):"
    else:
        header = ("Deferred tool catalog (call schemas via "
                  f"`{TOOL_DESCRIBE_NAME}`, invoke via `{TOOL_CALL_NAME}`):")

    def assemble_if_fits(modes: dict[str, str], builtin_mode: str = "names") -> Optional[str]:
        # Headless one-tool lines go first, straight under the catalog header: placed between
        # groups they would read as members of the group above them.
        singles = [render_group(label, modes[label]) for label in sorted(groups)
                   if len(groups[label]) == 1 and modes[label] != "summary"]
        available_blocks = {label: render_group(label, modes[label]) for label in groups
                            if len(groups[label]) > 1 or modes[label] == "summary"}
        unavailable_blocks = {
            row["name"]: (
                f"{row['name']} ({row['tool_count']} tools unavailable: {row['unavailable']})"
                if row.get("tool_count") is not None
                else f"{row['name']} (tools unavailable: {row['unavailable']})"
            )
            for row in unavailable
        }
        blocks = [
            available_blocks[label] if label in available_blocks else unavailable_blocks[label]
            for label in sorted(available_blocks | unavailable_blocks)
        ]
        parts = [header]
        builtin_block = render_builtin(builtin_mode)
        if builtin_block is not None:
            parts.append(builtin_block)
        text = "\n".join(parts + singles + blocks)
        return text if math.ceil(len(text) / CHARS_PER_TOKEN) <= max_tokens else None

    for builtin_mode in (("names",) if compact else ("full", "names")):
        for mode in (("names",) if compact else ("full", "names")):
            text = assemble_if_fits({lbl: mode for lbl in groups}, builtin_mode)
            if text is not None:
                return text, "full" if builtin_mode == mode == "full" else "names"
    # 3. Collapse the LARGEST rendered groups first (deterministic: size then label); the servers
    # left uncollapsed get their full lines back when those fit, else names-only.
    summarized: set[str] = set()
    for lbl in sorted(groups, key=lambda lbl: (-len(render_group(lbl, "names")), lbl)):
        summarized.add(lbl)
        for builtin_mode in (("names",) if compact else ("full", "names")):
            for rest in (("names",) if compact else ("full", "names")):
                text = assemble_if_fits(
                    {g: "summary" if g in summarized else rest for g in groups}, builtin_mode)
                if text is not None:
                    return text, "groups" if len(summarized) == len(groups) else "mixed"
    if builtin_sorted:
        # Hard floor: the builtin discovery names survive any budget. Extension summaries are
        # dropped before a builtin name is ever lost.
        text = assemble_if_fits({g: "summary" for g in groups}, "names")
        if text is not None:
            return text, "groups" if groups else "names"
        return "\n".join([header, render_builtin("names")]), "groups" if groups else "names"
    return None, "none"


def build_compact_catalog_listing(
    deferrable: list[dict[str, Any]], *, max_tokens: int = 2000) -> tuple[Optional[str], str]:
    """Names-only catalog listing for one-shot sessions (comma-separated names per group)
    — skips the full one-line-per-tool form that doubles the bridge size in -z/-q runs."""
    return build_catalog_listing_with_form(
        deferrable, max_tokens=max_tokens, compact=True, include_describe=False)
