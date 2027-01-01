"""Cross-turn tool-result dedup: per-task store, policy base and config.

[CN-fork] P-110 — a tool result whose content is already in the conversation context is
answered with a compact JSON pointer (stub) instead of re-sending the body. One store
serves every builtin tool, keyed by task (``sandbox_key:task_id``); a context boundary
(compression / prune / micro-compaction / native checkpoint) only advances the task's
generation, so the first repeat after a boundary returns full content again.

Three shapes share this module:

* **keyed** (Form A) — look up before the expensive work; a served entry whose version
  still matches answers with the stub (read_file, skill_view, vision_analyze, ...).
* **fingerprint** (Form B) — the tool already ran; compare the result digest with the
  entry recorded for the same request key (search_files, skills_list, web_*, ...). The
  pass lives in ``tools/result_dedup_dispatch.py`` and is called from the one result funnel
  ``agent/tool_executor.py::_commit_tool_result``.
* **cross-tool** (Form C) — a content digest recorded by any read-only tool can answer a
  different tool's result with a pointer to the earlier result.

Nothing here rewrites history and nothing here refuses a call: a hit is always a stub.
"""

from __future__ import annotations

import logging
import threading
import time
import xxhash
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("tools.result_dedup")

DEFAULT_MIN_TOKENS = 120
DEFAULT_VISION_TTL_MINUTES = 30.0
DEFAULT_WEB_TTL_MINUTES = 20.0
DEFAULT_FEISHU_TTL_MINUTES = 10.0
DEFAULT_NAMESPACE_CAP = 256
DEFAULT_EVICT_BATCH = 64
DEFAULT_MAX_TASKS = 512
# chars/4 — the repo-wide token estimate (tools/budget_config.py CHARS_PER_TOKEN convention).
CHARS_PER_TOKEN = 4


def xxh64_hex(text: str) -> str:
    """Stable 64-bit content digest (hex) for a result or a normalized content field."""
    return xxhash.xxh64(text.encode("utf-8", "replace")).hexdigest()


def _tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN


# ── configuration ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ToolDedupSettings:
    enabled: bool = True
    min_tokens: int | None = None
    ttl_minutes: float | None = None


@dataclass(frozen=True, slots=True)
class ResultDedupConfig:
    """Resolved ``result_dedup`` config.yaml section (read on every call, never cached)."""

    enabled: bool = True
    min_tokens: int = DEFAULT_MIN_TOKENS
    web_ttl_minutes: float | None = None
    vision_ttl_minutes: float = DEFAULT_VISION_TTL_MINUTES
    cross_tool: bool = True
    tools: dict = field(default_factory=dict)

    def tool(self, tool_name: str) -> ToolDedupSettings:
        raw = self.tools.get(tool_name) if isinstance(self.tools, dict) else None
        if not isinstance(raw, dict):
            return ToolDedupSettings(enabled=True)
        return ToolDedupSettings(
            enabled=bool(raw.get("enabled", True)),
            min_tokens=_positive_int(raw.get("min_tokens")),
            ttl_minutes=_positive_float(raw.get("ttl_minutes")),
        )


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _positive_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def load_result_dedup_config() -> ResultDedupConfig:
    """Read ``result_dedup`` from config.yaml through the mtime-cached readonly loader.

    Multi-profile gateways share one process, so the value is read per call (the loader
    itself caches by file signature) instead of a module constant.
    """
    try:
        from hermes_cli.config import load_config_readonly
        data = load_config_readonly()
    except Exception:  # health: allow BLE001 -- unreadable config falls back to the shipped defaults
        logger.debug("result_dedup config unreadable; using defaults", exc_info=True)
        data = {}
    block = data.get("result_dedup") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return ResultDedupConfig()
    enabled = block.get("enabled", True)
    min_tokens = _positive_int(block.get("min_tokens"))
    return ResultDedupConfig(
        enabled=bool(enabled),
        min_tokens=DEFAULT_MIN_TOKENS if min_tokens is None else min_tokens,
        web_ttl_minutes=_positive_float(block.get("web_ttl_minutes")),
        vision_ttl_minutes=_positive_float(block.get("vision_ttl_minutes")) or DEFAULT_VISION_TTL_MINUTES,
        cross_tool=bool(block.get("cross_tool", True)),
        tools=block.get("tools") if isinstance(block.get("tools"), dict) else {},
    )


def web_dedup_enabled() -> bool:
    """Web-class dedup follows ``web.cache_enabled`` (both are the same vendor-call cache)."""
    try:
        from tools.web_result_cache import cache_enabled
        return bool(cache_enabled())
    except Exception:  # health: allow BLE001 -- unreadable web config keeps dedup on with the default TTL
        logger.debug("web dedup gate unreadable; defaulting on", exc_info=True)
        return True


def web_ttl_seconds(cfg: ResultDedupConfig) -> float:
    """``result_dedup.web_ttl_minutes`` else ``web.cache_ttl_minutes`` (clamped 1..1440 min)."""
    if cfg.web_ttl_minutes:
        return cfg.web_ttl_minutes * 60.0
    try:
        from tools.web_result_cache import ttl_seconds
        return float(ttl_seconds())
    except Exception:  # health: allow BLE001 -- unreadable web config falls back to the documented 20 min
        logger.debug("web TTL unreadable; using default", exc_info=True)
        return DEFAULT_WEB_TTL_MINUTES * 60.0


# ── store ────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class DedupEntry:
    """One served result: how to recognize it again and where it lives in the context."""

    namespace: str
    key: tuple
    digest: str
    content_digest: str = ""
    tool: str = ""
    lines: int = 0
    chars: int = 0
    tokens: int = 0
    created_at: float = 0.0
    generation: int = 0
    seq: int = 0
    path: str | None = None
    persisted_path: str | None = None
    meta: dict = field(default_factory=dict)


class _TaskState:
    __slots__ = ("digests", "entries", "generation", "hits", "saved_tokens", "seq_counter", "served")

    def __init__(self) -> None:
        self.generation = 0
        self.entries: dict[tuple[str, tuple], DedupEntry] = {}
        self.served: set[tuple[str, tuple]] = set()
        self.hits: dict[tuple[str, tuple], int] = {}
        self.seq_counter = 0
        self.digests: dict[str, list[tuple[str, tuple]]] = {}
        self.saved_tokens = 0


class ResultDedupStore:
    """Per-task dedup state behind one lock: namespace partitions, generation, caps.

    The store never decides whether a tool may fold a result — :class:`ToolDedupPolicy`
    and the dispatcher do. It only remembers what was served and answers lookups.
    """

    def __init__(self, *, namespace_cap: int = DEFAULT_NAMESPACE_CAP,
                 evict_batch: int = DEFAULT_EVICT_BATCH, max_tasks: int = DEFAULT_MAX_TASKS) -> None:
        self._lock = threading.RLock()
        self._tasks: OrderedDict[str, _TaskState] = OrderedDict()
        self._namespace_cap = namespace_cap
        self._evict_batch = evict_batch
        self._max_tasks = max_tasks

    # -- internal helpers (lock held) ----------------------------------------

    def _state(self, task_key: str) -> _TaskState | None:
        state = self._tasks.get(task_key)
        if state is not None:
            self._tasks.move_to_end(task_key)
        return state

    def _state_for_write(self, task_key: str) -> _TaskState:
        state = self._state(task_key)
        if state is None:
            state = _TaskState()
            self._tasks[task_key] = state
            while len(self._tasks) > self._max_tasks:
                self._tasks.popitem(last=False)
        return state

    @staticmethod
    def _unindex_digest(state: _TaskState, entry: DedupEntry) -> None:
        if not entry.content_digest:
            return
        bucket = state.digests.get(entry.content_digest)
        if not bucket:
            return
        bucket[:] = [ref for ref in bucket if ref != (entry.namespace, entry.key)]
        if not bucket:
            state.digests.pop(entry.content_digest, None)

    def _drop(self, state: _TaskState, namespace: str, key: tuple) -> None:
        entry = state.entries.pop((namespace, key), None)
        state.served.discard((namespace, key))
        state.hits.pop((namespace, key), None)
        if entry is not None:
            self._unindex_digest(state, entry)

    # -- reads ----------------------------------------------------------------

    def generation(self, task_key: str) -> int:
        with self._lock:
            state = self._state(task_key)
            return state.generation if state is not None else 0

    def lookup(self, task_key: str, namespace: str, key: tuple, *,
               ttl_s: float | None = None, require_served: bool = True) -> DedupEntry | None:
        """The entry for ``(namespace, key)``, or None when missing, expired or not served
        in the current generation."""
        with self._lock:
            state = self._state(task_key)
            if state is None:
                return None
            ref = (namespace, key)
            entry = state.entries.get(ref)
            if entry is None:
                return None
            if ttl_s is not None and time.time() - entry.created_at > ttl_s:
                self._drop(state, namespace, key)
                return None
            if require_served and not self._is_currently_served(state, entry):
                return None
            return entry

    @staticmethod
    def _is_currently_served(state: _TaskState, entry: DedupEntry) -> bool:
        return entry.generation == state.generation and (entry.namespace, entry.key) in state.served

    def is_served(self, task_key: str, namespace: str, key: tuple) -> bool:
        """True when this key's content was served in the current generation."""
        with self._lock:
            state = self._state(task_key)
            entry = state.entries.get((namespace, key)) if state is not None else None
            return entry is not None and self._is_currently_served(state, entry)

    def served_entries(self, task_key: str, namespace: str) -> list[DedupEntry]:
        """Entries of *namespace* served in the current generation (snapshot list)."""
        with self._lock:
            state = self._state(task_key)
            if state is None:
                return []
            return [entry for ref, entry in state.entries.items()
                    if ref[0] == namespace and self._is_currently_served(state, entry)]

    def lookup_content(self, task_key: str, content_digest: str, *,
                       exclude_namespace: str | None = None) -> DedupEntry | None:
        """Form C: an earlier same-generation entry (any namespace) with this content digest."""
        if not content_digest:
            return None
        with self._lock:
            state = self._state(task_key)
            if state is None:
                return None
            for namespace, key in state.digests.get(content_digest, ()):
                if namespace == exclude_namespace:
                    continue
                entry = state.entries.get((namespace, key))
                if entry is None or entry.generation != state.generation:
                    continue
                if self._is_currently_served(state, entry) or entry.persisted_path:
                    return entry
        return None

    def saved_tokens(self, task_key: str) -> int:
        with self._lock:
            state = self._state(task_key)
            return state.saved_tokens if state is not None else 0

    def hits(self, task_key: str, namespace: str, key: tuple) -> int:
        with self._lock:
            state = self._state(task_key)
            return state.hits.get((namespace, key), 0) if state is not None else 0

    def task_count(self) -> int:
        with self._lock:
            return len(self._tasks)

    # -- writes ---------------------------------------------------------------

    def record(self, task_key: str, entry: DedupEntry, *, mark_served: bool = True) -> DedupEntry:
        """Insert/replace *entry* under its namespace+key; assigns ``seq`` on first insert."""
        with self._lock:
            state = self._state_for_write(task_key)
            ref = (entry.namespace, entry.key)
            if ref not in state.entries:
                self._evict_for_capacity(state, entry.namespace)
            previous = state.entries.get(ref)
            if previous is not None:
                self._unindex_digest(state, previous)
            if not entry.seq:
                state.seq_counter += 1
                entry.seq = state.seq_counter
            entry.generation = state.generation
            entry.created_at = time.time()
            state.entries[ref] = entry
            if mark_served:
                state.served.add(ref)
            else:
                state.served.discard(ref)
            self._index_digest(state, entry)
            return entry

    def _evict_for_capacity(self, state: _TaskState, namespace: str) -> None:
        same_namespace = [ref for ref in state.entries if ref[0] == namespace]
        if len(same_namespace) < self._namespace_cap:
            return
        for ref in same_namespace[: self._evict_batch]:
            self._drop(state, ref[0], ref[1])

    @staticmethod
    def _index_digest(state: _TaskState, entry: DedupEntry) -> None:
        if not entry.content_digest:
            return
        bucket = state.digests.setdefault(entry.content_digest, [])
        ref = (entry.namespace, entry.key)
        if ref not in bucket:
            bucket.append(ref)

    def bump_hits(self, task_key: str, namespace: str, key: tuple) -> int:
        with self._lock:
            state = self._state(task_key)
            if state is None:
                return 0
            ref = (namespace, key)
            state.hits[ref] = state.hits.get(ref, 0) + 1
            return state.hits[ref]

    def add_saved_tokens(self, task_key: str, tokens: int) -> int:
        with self._lock:
            state = self._state_for_write(task_key)
            state.saved_tokens += max(int(tokens), 0)
            return state.saved_tokens

    def reset(self, task_key: str | None = None) -> int:
        """Advance the generation (one task, or all when None): entries and digests survive,
        served/hits do not, so the first repeat after a boundary serves full content again."""
        with self._lock:
            states = ([self._state(task_key)] if task_key is not None else list(self._tasks.values()))
            generation = 0
            for state in states:
                if state is None:
                    continue
                state.generation += 1
                state.served.clear()
                state.hits.clear()
                generation = state.generation
            return generation

    def invalidate_path(self, task_key: str, path: str) -> None:
        """Drop every namespace entry recorded for *path* (file edited/written)."""
        resolved = str(path)
        with self._lock:
            state = self._state(task_key)
            if state is None:
                return
            hits = [ref for ref, entry in state.entries.items()
                    if entry.path == resolved or (entry.key and entry.key[0] == resolved)]
            for namespace, key in hits:
                self._drop(state, namespace, key)

    def invalidate_namespace(self, task_key: str, namespace: str) -> None:
        with self._lock:
            state = self._state(task_key)
            if state is None:
                return
            hits = [ref for ref in state.entries if ref[0] == namespace]
            for ref_namespace, key in hits:
                self._drop(state, ref_namespace, key)

    def invalidate_key(self, task_key: str, namespace: str, key: tuple) -> None:
        with self._lock:
            state = self._state(task_key)
            if state is not None:
                self._drop(state, namespace, key)

    def forget(self, task_key: str) -> None:
        with self._lock:
            self._tasks.pop(task_key, None)

    def forget_all(self) -> None:
        """Drop every task's state (test hygiene / session teardown)."""
        with self._lock:
            self._tasks.clear()


_STORE = ResultDedupStore()


def get_result_dedup_store() -> ResultDedupStore:
    """The process-wide store (tests may swap or clear it via the helpers below)."""
    return _STORE


def dedup_task_key(task_id: str | None) -> str | None:
    """Isolation key ``sandbox_key:task_id`` (or plain task_id without a hosted scope).

    ``task_id`` None/empty: no dedup at all ("default" is a valid task id).
    """
    if not task_id:
        return None
    try:
        from tools.environments.sandbox_scope import current_sandbox_key
        sandbox = current_sandbox_key()
    except Exception:  # health: allow BLE001 -- no hosted scope available means the plain task key
        logger.debug("sandbox key lookup failed; using plain task key", exc_info=True)
        sandbox = ""
    return f"{sandbox}:{task_id}" if sandbox else str(task_id)


def reset_result_dedup(task_id: str | None = None) -> None:
    """Context-boundary hook: advance the generation for one task, or all when None."""
    store = _STORE
    key = dedup_task_key(task_id) if task_id else None
    store.reset(key)


def reset_all_result_dedup() -> None:
    """Drop every task's state (test hygiene / session teardown)."""
    _STORE.forget_all()


def forget_result_dedup(task_id: str | None) -> None:
    key = dedup_task_key(task_id)
    if key:
        _STORE.forget(key)


def invalidate_result_dedup_path(task_id: str | None, resolved_path: str) -> None:
    key = dedup_task_key(task_id)
    if key:
        _STORE.invalidate_path(key, resolved_path)


def invalidate_result_dedup_namespace(task_id: str | None, namespace: str) -> None:
    key = dedup_task_key(task_id)
    if key:
        _STORE.invalidate_namespace(key, namespace)


def invalidate_result_dedup_key(task_id: str | None, namespace: str, key: tuple) -> None:
    task_key = dedup_task_key(task_id)
    if task_key:
        _STORE.invalidate_key(task_key, namespace, key)


def result_dedup_saved_tokens(task_id: str | None) -> int:
    key = dedup_task_key(task_id)
    return _STORE.saved_tokens(key) if key else 0


# ── result inspection helpers ────────────────────────────────────────────────


def split_json_result(result: Any) -> tuple[str, str]:
    """``(json_object_text, trailing_text)`` for a tool result string.

    Tool results may carry a trailing notice (``<system-reminder>`` dedup reminder, exploration
    budget notice); the JSON body is what identifies the content, the trailer is not. A non-JSON
    result yields ``("", result)``.
    """
    if not isinstance(result, str):
        return "", ""
    stripped = result.lstrip()
    if not stripped.startswith("{"):
        return "", result
    try:
        import json
        _, end = json.JSONDecoder().raw_decode(stripped)
    except Exception:  # health: allow BLE001 -- a malformed/truncated JSON result is not a payload
        return "", result
    return stripped[:end], stripped[end:]


def result_payload_text(result: Any) -> str:
    """The result's JSON object text when it has one, else the result string itself."""
    body, _trailer = split_json_result(result)
    return body or (result if isinstance(result, str) else "")


def parse_result_object(result: Any) -> dict | None:
    """The JSON object a tool result carries, or None (multimodal dicts are not text results)."""
    if isinstance(result, dict):
        return None if result.get("_multimodal") else result
    body, _trailer = split_json_result(result)
    if not body:
        return None
    try:
        import orjson
        parsed = orjson.loads(body)
    except Exception:  # health: allow BLE001 -- a non-JSON result is simply not a dedup candidate
        return None
    return parsed if isinstance(parsed, dict) else None


def is_dedup_stub(result: Any) -> bool:
    """True when *result* is already a dedup pointer (never re-dedup or re-record one)."""
    parsed = parse_result_object(result)
    return bool(parsed and parsed.get("dedup") is True and parsed.get("content_returned") is False)


def is_error_result(result: Any) -> bool:
    """True for error/refusal/timeout payloads: never cached, never deduped."""
    if result is None:
        return True
    if isinstance(result, str) and result.startswith(
            ("Error executing tool", "[Tool execution cancelled", "[Tool execution timed out")):
        return True
    parsed = parse_result_object(result)
    if not parsed:
        return False
    if parsed.get("guardrail_refusal") is True or parsed.get("success") is False:
        return True
    if "error" in parsed and parsed.get("error"):
        return True
    return bool(parsed.get("blocked") is True or parsed.get("blocked_by_policy"))


def bypass_reason() -> str | None:
    """Why this call must skip dedup entirely (None = eligible)."""
    from tools.file_tools_read_tracking import is_programmatic_tool_call
    from tools.skill_provenance import is_background_review
    if is_background_review():
        return "background_review"
    if is_programmatic_tool_call():
        return "programmatic"
    return None


# ── policy base + call context ───────────────────────────────────────────────


@dataclass(slots=True)
class DedupCallContext:
    """Everything a policy reads: the call identity, its args, its version and its result."""

    tool_name: str
    args: dict
    task_id: str | None
    result: str | None = None
    version: Any = None
    extra: dict = field(default_factory=dict)

    @property
    def task_key(self) -> str | None:
        return dedup_task_key(self.task_id)


class ToolDedupPolicy(ABC):
    """One tool (or tool group): request key, freshness version, stub and digest.

    Subclasses only declare what makes their tool's result identifiable; the control flow
    (lookup → stub / execute → record) lives in ``tools/result_dedup_engine.py``.
    """

    namespace: str = ""
    tool_names: tuple[str, ...] = ()
    form: str = "fingerprint"  # "keyed" (Form A) | "fingerprint" (Form B)
    # None = follow the global ``result_dedup.min_tokens``; a policy with its own threshold
    # (read_file/skill_view/vision 0, todo_list 500) declares that number instead.
    default_min_tokens: int | None = None
    default_ttl_s: float | None = None
    # Form C: may this policy's recorded content answer another tool's identical content?
    cross_tool = True

    @abstractmethod
    def key(self, ctx: DedupCallContext) -> tuple | None:
        """Normalized request key, or None when this call is not a dedup candidate."""

    def accepts(self, ctx: DedupCallContext) -> bool:
        """Extra per-call acceptance (args shape, route gates)."""
        return ctx.tool_name in self.tool_names

    def version(self, ctx: DedupCallContext) -> Any:
        """Freshness token (file metadata tuple, content hash). None = digest/TTL only."""
        return None

    def digest(self, ctx: DedupCallContext) -> str:
        """Digest of the served payload (default: xxh64 of the JSON body / result string)."""
        from tools.result_dedup import result_payload_text
        return xxh64_hex(result_payload_text(ctx.result))

    def content_digest(self, ctx: DedupCallContext) -> str:
        """Form C digest: the payload's content when the result carries a ``content`` field."""
        parsed = parse_result_object(ctx.result)
        content = parsed.get("content") if parsed else None
        if isinstance(content, str) and content:
            return xxh64_hex(content)
        return self.digest(ctx)

    def stub(self, ctx: DedupCallContext, entry: DedupEntry, *, saved_chars: int = 0,
             persisted_path: str | None = None) -> str:
        """The pointer JSON; policies with a legacy stub shape override this."""
        return default_stub_payload(self, ctx, entry, saved_chars=saved_chars,
                                    persisted_path=persisted_path)

    def hint(self, ctx: DedupCallContext) -> str:
        """How the model can get a fresh view when the stub is not enough."""
        return ("Change the arguments for a different view; after context compression the "
                "full result is served again.")

    def recordable(self, ctx: DedupCallContext) -> bool:
        """False for a success payload that must not be cached (e.g. a blocked web page)."""
        return True

    def ttl_s(self, ctx: DedupCallContext) -> float | None:
        return self.default_ttl_s

    def meta(self, ctx: DedupCallContext) -> dict:
        """Extra metadata stored with the entry (version, path, line counts, ...)."""
        return {"version": ctx.version} if ctx.version is not None else {}


def default_stub_payload(policy: ToolDedupPolicy, ctx: DedupCallContext, entry: DedupEntry, *,
                         saved_chars: int = 0, persisted_path: str | None = None) -> str:
    """The unified pointer JSON (valid JSON, actionable, no hashes)."""
    import orjson
    earlier_tool = entry.tool or entry.namespace
    same_tool = earlier_tool == ctx.tool_name
    payload: dict[str, Any] = {
        "success": True,
        "status": "unchanged",
        "dedup": True,
        "content_returned": False,
        "tool": ctx.tool_name,
        "earlier": {
            "tool": earlier_tool,
            "seq": entry.seq,
            "lines": entry.lines,
            "chars": entry.chars,
        },
        "saved_chars": saved_chars or entry.chars,
    }
    if persisted_path:
        payload["persisted_output"] = persisted_path
        payload["message"] = (
            f"Same result as your earlier {earlier_tool} result (seq {entry.seq}); it is unchanged, and "
            f"the full content is still saved at {persisted_path} (Full output saved to: {persisted_path}). "
            "Read that file if you need the details instead of re-running the call.")
    elif same_tool:
        payload["message"] = (
            f"Same result as your earlier {ctx.tool_name} result (seq {entry.seq}): the content is "
            "unchanged and still in your context — refer to that result instead of calling "
            f"{ctx.tool_name} again.")
    else:
        payload["message"] = (
            f"Same content as your earlier {earlier_tool} result (seq {entry.seq}): it is unchanged "
            "and still in your context — refer to that result instead of requesting this content again.")
    payload["hint"] = policy.hint(ctx)
    return orjson.dumps(payload).decode("utf-8")
