"""Per-tool dedup policies for the builtin tools (one class per tool or tool family).

Each policy only declares what identifies its tool's result: the request key, the
freshness version, the stub shape and the digest. The control flow lives in
``tools/result_dedup_engine.py`` and ``tools/result_dedup_dispatch.py``.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

import xxhash

from tools.result_dedup import (
    CHARS_PER_TOKEN,
    DEFAULT_FEISHU_TTL_MINUTES,
    DedupCallContext,
    DedupEntry,
    ToolDedupPolicy,
    bypass_reason,
    dedup_task_key,
    get_result_dedup_store,
    load_result_dedup_config,
    parse_result_object,
    web_dedup_enabled,
    web_ttl_seconds,
    xxh64_hex,
)
from tools.result_dedup_engine import keyed_lookup, keyed_record, resolve_gate

logger = logging.getLogger("tools.result_dedup")

_LINE_GUTTER_RE = re.compile(r"^\s*\d+\|", re.MULTILINE)

# Same wording the removed tools/skills_tool_dedup.py served; existing tests assert it verbatim.
SKILL_VIEW_DEDUP_MESSAGE = (
    "Skill content unchanged since it was loaded earlier in this "
    "conversation — refer to the earlier skill_view result; it is still "
    "current and complete. (Re-issued after context compression, this "
    "returns the full content again.)")


def _freeze(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _canonical_args(args: dict) -> tuple:
    return tuple(sorted((str(k), _freeze(v)) for k, v in (args or {}).items() if v is not None))


def _norm_text(text: Any) -> str:
    return " ".join(str(text or "").split())


# ── read_file (keyed, migrated from file_tools) ──────────────────────────────


class ReadFilePolicy(ToolDedupPolicy):
    """Migrated read_file dedup: same key/version/stub shape and trigger conditions.

    The stub stays the legacy five-field JSON (``status/message/path/dedup/
    content_returned``) so ``file_tools_write_guards._is_internal_file_status_text`` and the
    existing guard tests keep matching; seq/saved chars are tracked internally.
    """

    namespace = "read_file"
    tool_names = ("read_file",)
    form = "keyed"
    default_min_tokens = 0  # legacy trigger: every served read region dedups, whatever its size
    cross_tool = True

    def key(self, ctx: DedupCallContext) -> tuple | None:
        extra = ctx.extra
        resolved = extra.get("resolved")
        if not resolved:
            return None
        return (resolved, extra.get("offset"), extra.get("limit"))

    def accepts(self, ctx: DedupCallContext) -> bool:
        return ctx.tool_name == "read_file" and ctx.extra.get("version") is not None

    def version(self, ctx: DedupCallContext) -> Any:
        return ctx.extra.get("version")

    def stub(self, ctx: DedupCallContext, entry: DedupEntry, *, saved_chars: int = 0,
             persisted_path: str | None = None) -> str:
        import orjson
        from tools.file_tools_write_guards import _READ_DEDUP_STATUS_MESSAGE
        extra = ctx.extra
        requested = (extra.get("resolved"), extra.get("offset"), extra.get("limit"))
        if entry.key == requested:
            message = _READ_DEDUP_STATUS_MESSAGE
        else:
            start = int(extra.get("offset") or 1)
            end = min(start + int(extra.get("limit") or 1) - 1,
                      entry.meta.get("total_lines") or start + int(extra.get("limit") or 1) - 1)
            earlier_offset = entry.meta.get("offset")
            earlier_limit = entry.meta.get("limit")
            message = (
                f"File unchanged since last read. lines {start}-{end} already in your earlier "
                f"read_file result (offset={earlier_offset}, limit={earlier_limit}) — refer to that "
                "result instead of re-reading.")
        return orjson.dumps({
            "status": "unchanged",
            "message": message,
            "path": extra.get("path"),
            "dedup": True,
            "content_returned": False,
        }).decode("utf-8")

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Read a different line range with offset/limit, or rely on the earlier result; "
                "after context compression the full content is served again.")


READ_FILE_POLICY = ReadFilePolicy()


def _read_file_ctx(task_id: str | None, *, resolved: str, offset: int, limit: int,
                   version: Any, path: str) -> DedupCallContext:
    return DedupCallContext(
        tool_name="read_file",
        args={"path": path, "offset": offset, "limit": limit},
        task_id=task_id,
        extra={"resolved": resolved, "offset": offset, "limit": limit,
               "version": version, "path": path},
    )


def read_file_dedup_hit(task_id: str | None, *, resolved: str, offset: int, limit: int,
                        version: Any, path: str) -> str | None:
    """Stub when this exact region — or a served range covering it at the same version — is
    already in this generation's context; None otherwise."""
    if version is None or not task_id or bypass_reason() is not None:
        return None
    ctx = _read_file_ctx(task_id, resolved=resolved, offset=offset, limit=limit, version=version, path=path)
    gate = resolve_gate(READ_FILE_POLICY, ctx)
    task_key = dedup_task_key(task_id)
    if not gate.enabled or not task_key:
        return None
    store = get_result_dedup_store()
    key = (resolved, offset, limit)
    exact = store.lookup(task_key, READ_FILE_POLICY.namespace, key, ttl_s=gate.ttl_s)
    if exact is not None and exact.meta.get("version") == version:
        store.bump_hits(task_key, READ_FILE_POLICY.namespace, key)
        store.add_saved_tokens(task_key, exact.tokens)
        logger.debug("result_dedup hit tool=read_file seq=%s exact=True", exact.seq)
        return READ_FILE_POLICY.stub(ctx, exact, saved_chars=exact.chars)
    covering = _covering_read_entry(store, task_key, resolved, offset, limit, version)
    if covering is None:
        return None
    store.bump_hits(task_key, READ_FILE_POLICY.namespace, covering.key)
    store.add_saved_tokens(task_key, covering.tokens)
    logger.debug("result_dedup hit tool=read_file seq=%s covering=True", covering.seq)
    return READ_FILE_POLICY.stub(ctx, covering, saved_chars=covering.chars)


def _covering_read_entry(store, task_key: str, resolved: str, offset: int, limit: int,
                         version: Any) -> DedupEntry | None:
    if not isinstance(offset, int) or not isinstance(limit, int):
        return None
    for entry in store.served_entries(task_key, READ_FILE_POLICY.namespace):
        meta = entry.meta
        start, end, total = meta.get("offset"), meta.get("end_line"), meta.get("total_lines")
        if entry.path != resolved or meta.get("version") != version:
            continue
        if not isinstance(start, int) or not isinstance(end, int):
            continue
        if start > offset or end < offset:
            continue
        if isinstance(total, int) and total > 0 and offset > total:
            continue
        want_end = offset + limit - 1
        if isinstance(total, int) and total > 0:
            want_end = min(want_end, total)
        if end >= want_end:
            return entry
    return None


def read_file_dedup_record(task_id: str | None, *, resolved: str, offset: int, limit: int,
                           version: Any, path: str, end_line: int, total_lines: Any,
                           chars: int, content_digest: str = "") -> DedupEntry | None:
    """Record a served read at *version* (only called when the snapshot was stable)."""
    if version is None or not task_id or bypass_reason() is not None:
        return None
    ctx = _read_file_ctx(task_id, resolved=resolved, offset=offset, limit=limit, version=version, path=path)
    gate = resolve_gate(READ_FILE_POLICY, ctx)
    task_key = dedup_task_key(task_id)
    if not gate.enabled or not task_key:
        return None
    lines = max(int(end_line) - int(offset) + 1, 1) if isinstance(end_line, int) else 0
    entry = DedupEntry(
        namespace=READ_FILE_POLICY.namespace,
        key=(resolved, offset, limit),
        digest="",
        content_digest=content_digest,
        tool="read_file",
        lines=lines,
        chars=chars,
        tokens=chars // CHARS_PER_TOKEN,
        path=resolved,
        meta={"version": version, "path": resolved, "offset": offset, "limit": limit,
              "end_line": end_line, "total_lines": total_lines},
    )
    return get_result_dedup_store().record(task_key, entry, mark_served=True)


def read_file_content_digest(content: str | None) -> str:
    """Form C digest of a read_file body with the ``N|`` line gutter stripped."""
    if not isinstance(content, str) or not content:
        return ""
    return xxh64_hex(_LINE_GUTTER_RE.sub("", content))


# ── skill_view (keyed, migrated from skills_tool_dedup) ──────────────────────


class SkillViewPolicy(ToolDedupPolicy):
    namespace = "skill_view"
    tool_names = ("skill_view",)
    form = "keyed"
    default_min_tokens = 0  # legacy trigger: every repeated identical view dedups
    cross_tool = True

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return (ctx.extra.get("skill_name") or "", ctx.extra.get("file_path") or "")

    def version(self, ctx: DedupCallContext) -> Any:
        return ctx.extra.get("version")

    def stub(self, ctx: DedupCallContext, entry: DedupEntry, *, saved_chars: int = 0,
             persisted_path: str | None = None) -> str:
        import json
        return json.dumps({
            "success": True, "status": "unchanged",
            "name": ctx.extra.get("skill_name") or "",
            "file": ctx.extra.get("file_path") or "SKILL.md",
            "dedup": True, "content_returned": False,
            "message": SKILL_VIEW_DEDUP_MESSAGE}, ensure_ascii=False)

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Pass file_path for a linked file, or rely on the earlier skill_view result; "
                "after context compression the full content is served again.")


SKILL_VIEW_POLICY = SkillViewPolicy()


def dedup_skill_view_result(task_id: str | None, name: str, file_path: str | None,
                            payload: dict, result: str) -> str | None:
    """Skill_view repeat dedup: the unchanged stub for a byte-identical repeat, else record."""
    if not task_id or not isinstance(payload, dict):
        return None
    if payload.get("setup_needed") or payload.get("readiness_status") == "setup_needed":
        return None
    if bypass_reason() is not None:
        return None
    resolved = str(payload.get("name") or name)
    version = hashlib.sha256(result.encode("utf-8")).hexdigest()
    ctx = DedupCallContext(
        tool_name="skill_view",
        args={"name": name, "file_path": file_path},
        task_id=task_id,
        result=result,
        extra={"skill_name": resolved, "file_path": file_path or "", "version": version},
    )
    stub = keyed_lookup(SKILL_VIEW_POLICY, ctx)
    if stub is not None:
        return stub
    keyed_record(SKILL_VIEW_POLICY, ctx, result, version=version)
    return None


# ── Form B policies (post-execution fingerprint) ─────────────────────────────


class _FingerprintPolicy(ToolDedupPolicy):
    form = "fingerprint"


class SearchFilesPolicy(_FingerprintPolicy):
    namespace = "search_files"
    tool_names = ("search_files",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        from tools.file_operations_common import MAX_SEARCH_CONTEXT
        args = ctx.args
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return None
        try:
            raw_context = max(0, int(args.get("context") or 0))
        except (TypeError, ValueError):
            raw_context = 0
        return (
            pattern, args.get("target") or "content", args.get("path") or ".",
            args.get("file_glob") or "", args.get("limit") or 50, args.get("offset") or 0,
            args.get("output_mode") or "content", raw_context > MAX_SEARCH_CONTEXT,
            args.get("order") or "discovery",
        )

    def hint(self, ctx: DedupCallContext) -> str:
        return ("If you need a different view, change pattern/path/file_glob/offset; after "
                "context compression the full result is served again.")


class SkillListPolicy(_FingerprintPolicy):
    namespace = "skills_list"
    tool_names = ("skills_list",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return (ctx.args.get("category") or "",)

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Pass a category to narrow the list, or call skill_view(name) on a skill; after "
                "context compression the full list is served again.")


class SessionSearchPolicy(_FingerprintPolicy):
    namespace = "session_search"
    tool_names = ("session_search",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return _canonical_args(ctx.args) or ("all",)

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Change the query/window/detail for a different view; after context compression "
                "the full result is served again.")


class TodoPolicy(_FingerprintPolicy):
    namespace = "todo_list"
    tool_names = ("todo_list",)
    default_min_tokens = 500

    def accepts(self, ctx: DedupCallContext) -> bool:
        return ctx.tool_name == "todo_list" and ctx.args.get("todos") is None

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return ("read",)

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Write an update with todos=[...] to change the list; after context compression "
                "the full list is served again.")


class KanbanShowPolicy(_FingerprintPolicy):
    namespace = "kanban_show"
    tool_names = ("kanban_show",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return _canonical_args(ctx.args) or ("all",)


class KanbanListPolicy(_FingerprintPolicy):
    namespace = "kanban_list"
    tool_names = ("kanban_list",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return _canonical_args(ctx.args) or ("all",)


class KanbanAttachmentsPolicy(_FingerprintPolicy):
    namespace = "kanban_attachments"
    tool_names = ("kanban_attachments",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return _canonical_args(ctx.args) or ("all",)


class FeishuDocPolicy(_FingerprintPolicy):
    namespace = "feishu_doc_read"
    tool_names = ("feishu_doc_read",)
    default_ttl_s = DEFAULT_FEISHU_TTL_MINUTES * 60.0

    def key(self, ctx: DedupCallContext) -> tuple | None:
        token = ctx.args.get("doc_token")
        return (str(token).strip(),) if token else None

    def hint(self, ctx: DedupCallContext) -> str:
        return ("The document content is unchanged since the earlier read; after context "
                "compression or the cache TTL it is fetched again.")


class ReadTerminalPolicy(_FingerprintPolicy):
    namespace = "read_terminal"
    tool_names = ("read_terminal",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return (ctx.args.get("start_line"), ctx.args.get("count"))

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Page with start_line/count for a different window; after context compression "
                "the full pane is read again.")


class CatalogPolicy(_FingerprintPolicy):
    namespace = "manage_catalog"
    tool_names = ("manage_catalog",)

    def accepts(self, ctx: DedupCallContext) -> bool:
        return ctx.tool_name == "manage_catalog" and ctx.args.get("action") == "search"

    def key(self, ctx: DedupCallContext) -> tuple | None:
        return (ctx.args.get("action"), ctx.args.get("kind") or "", ctx.args.get("query") or "")

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Change query/kind for a different search; after context compression the "
                "results are served again.")


# ── web class (Form B; TTL follows web.cache_ttl_minutes) ────────────────────


class _WebPolicy(_FingerprintPolicy):
    def accepts(self, ctx: DedupCallContext) -> bool:
        return ctx.tool_name in self.tool_names and web_dedup_enabled()

    def ttl_s(self, ctx: DedupCallContext) -> float | None:
        return web_ttl_seconds(load_result_dedup_config())

    def recordable(self, ctx: DedupCallContext) -> bool:
        parsed = parse_result_object(ctx.result)
        if not parsed:
            return False
        if parsed.get("rescued_from") or (isinstance(parsed.get("data"), dict)
                                          and parsed["data"].get("rescued_from")):
            return False
        results = parsed.get("results")
        if isinstance(results, list):
            for entry in results:
                if isinstance(entry, dict) and (entry.get("error") or entry.get("blocked_by_policy")):
                    return False
        return True


class WebSearchPolicy(_WebPolicy):
    namespace = "web_search"
    tool_names = ("web_search",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        from tools.web_result_cache import bucket_limit, normalize_query
        query = normalize_query(str(ctx.args.get("query") or ""))
        if not query:
            return None
        try:
            limit = int(ctx.args.get("limit", 5))
        except (TypeError, ValueError):
            limit = 5
        return (query, bucket_limit(min(max(limit, 1), 100)))

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Change the query or limit for a different search; after context compression or "
                "the web cache TTL the search runs again.")


def _normalize_url(url: Any) -> str:
    from urllib.parse import urlsplit, urlunsplit
    raw = str(url or "").strip()
    try:
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
        if port in (None, 80 if scheme == "http" else 443 if scheme == "https" else -1):
            netloc = host
        else:
            netloc = f"{host}:{port}"
        return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
    except ValueError:
        return raw


class WebExtractPolicy(_WebPolicy):
    namespace = "web_extract"
    tool_names = ("web_extract",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        from tools.web_tools_truncate import _effective_char_limit
        urls = ctx.args.get("urls")
        if not isinstance(urls, list) or not urls:
            return None
        normalized = tuple(_normalize_url(url) for url in urls[:5])
        try:
            char_limit = _effective_char_limit(ctx.args.get("char_limit"))
        except Exception:  # health: allow BLE001 -- unreadable config keeps the default char limit in the key
            logger.debug("web_extract char limit unreadable", exc_info=True)
            char_limit = ctx.args.get("char_limit")
        return (normalized, ctx.args.get("format") or "markdown", char_limit)

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Change the urls or char_limit for different content; after context compression "
                "or the web cache TTL the pages are extracted again.")


class XSearchPolicy(_WebPolicy):
    namespace = "x_search"
    tool_names = ("x_search",)

    def key(self, ctx: DedupCallContext) -> tuple | None:
        from tools.web_result_cache import normalize_query
        args = ctx.args
        query = normalize_query(str(args.get("query") or ""))
        if not query:
            return None
        return (
            query, _freeze(args.get("allowed_x_handles")), _freeze(args.get("excluded_x_handles")),
            args.get("from_date") or "", args.get("to_date") or "",
            bool(args.get("enable_image_understanding", False)),
            bool(args.get("enable_video_understanding", False)),
        )

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Change the query, handles or dates for a different search; after context "
                "compression or the web cache TTL the search runs again.")


# ── vision / video (Form A, in-tool short-circuit) ───────────────────────────


def _media_source_info(source: str) -> tuple[str, str | None, str | None]:
    """``(image_key, source_version, source_kind)`` for an image/video source.

    ``source_kind`` is ``file`` (version = content fingerprint), ``data`` (version = the
    data URL hash) or ``url`` (no version; the vision TTL governs). ``skip`` as the kind means
    the local file could not be fingerprinted, so the call bypasses dedup.
    """
    from tools.vision_tools_history_budget import _image_key
    image_key = _image_key(source)
    if image_key.startswith("data:"):
        return image_key, image_key, "data"
    if image_key.startswith("file:"):
        path = image_key[len("file:"):]
        version = media_file_fingerprint(path)
        return image_key, version, ("file" if version is not None else "skip")
    return image_key, None, "url"


def media_file_fingerprint(path: str) -> str | None:
    """Content fingerprint of a local media file: (mtime_ns, size, xxh64) over full bytes up
    to 16 MiB, else a head/mid/tail 64 KiB sample. None when unreadable."""
    import os
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not os.path.isfile(path):
        return None
    digest = xxhash.xxh64()
    try:
        with open(path, "rb") as stream:
            if st.st_size <= 16 * 1024 * 1024:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            else:
                window = 64 * 1024
                digest.update(stream.read(window))
                stream.seek(max((st.st_size // 2) - window // 2, 0))
                digest.update(stream.read(window))
                stream.seek(max(st.st_size - window, 0))
                digest.update(stream.read(window))
    except OSError:
        return None
    return f"{st.st_size}:{st.st_mtime_ns}:{digest.hexdigest()}"


class VisionPolicy(ToolDedupPolicy):
    """Native/aux vision repeat dedup: image identity + normalized question + region + route.

    A hit returns a text stub before any image prep / vision LLM call and does NOT spend the
    ``vision.max_calls_per_image`` slot (that counter lives in the tool, after this check).
    """

    namespace = "vision_analyze"
    tool_names = ("vision_analyze",)
    form = "keyed"
    default_min_tokens = 0
    cross_tool = False

    def accepts(self, ctx: DedupCallContext) -> bool:
        return ctx.tool_name == "vision_analyze" and ctx.extra.get("source_kind") != "skip"

    def key(self, ctx: DedupCallContext) -> tuple | None:
        extra = ctx.extra
        if not extra.get("image_key"):
            return None
        return (extra["image_key"], extra["question"], extra.get("region"), extra.get("route"))

    def version(self, ctx: DedupCallContext) -> Any:
        return ctx.extra.get("source_version")

    def ttl_s(self, ctx: DedupCallContext) -> float | None:
        if ctx.extra.get("source_kind") != "url":
            return None
        return load_result_dedup_config().vision_ttl_minutes * 60.0

    def hint(self, ctx: DedupCallContext) -> str:
        return ("Ask a different question, pass a region to zoom, or re-run after the image "
                "file changes or the TTL expires.")


class VideoPolicy(VisionPolicy):
    namespace = "video_analyze"
    tool_names = ("video_analyze",)

    def accepts(self, ctx: DedupCallContext) -> bool:
        return ctx.tool_name == "video_analyze" and ctx.extra.get("source_kind") != "skip"


VISION_POLICY = VisionPolicy()
VIDEO_POLICY = VideoPolicy()


def _media_ctx(tool_name: str, task_id: str | None, source: str, question: str,
               region: Any, route: str) -> DedupCallContext:
    image_key, source_version, source_kind = _media_source_info(source)
    region_key = tuple(region) if isinstance(region, (list, tuple)) and region else None
    return DedupCallContext(
        tool_name=tool_name,
        args={"source": source, "question": question, "region": region, "route": route},
        task_id=task_id,
        extra={"image_key": image_key, "source_version": source_version,
               "source_kind": source_kind, "question": _norm_text(question),
               "region": region_key, "route": route},
    )


def media_dedup_hit(tool_name: str, task_id: str | None, *, source: str, question: str,
                    region: Any = None, route: str = "") -> str | None:
    """Text stub for a repeat vision_analyze/video_analyze call, else None."""
    if not isinstance(source, str) or not source.strip() or not task_id:
        return None
    policy = VISION_POLICY if tool_name == "vision_analyze" else VIDEO_POLICY
    ctx = _media_ctx(tool_name, task_id, source, question, region, route)
    return keyed_lookup(policy, ctx)


def media_dedup_record(tool_name: str, task_id: str | None, *, source: str, question: str,
                       result: Any, region: Any = None, route: str = "") -> None:
    """Record a successful vision/video analysis for the same key."""
    if not isinstance(source, str) or not source.strip() or not task_id:
        return
    parsed = parse_result_object(result) if isinstance(result, str) else None
    if isinstance(result, str):
        if not parsed or parsed.get("success") is not True:
            return
        if parsed.get("error") or not parsed.get("analysis"):
            return
        result_text = result
    elif isinstance(result, dict) and result.get("_multimodal") is True:
        result_text = str(result.get("text_summary") or "multimodal vision result")
    else:
        return
    policy = VISION_POLICY if tool_name == "vision_analyze" else VIDEO_POLICY
    ctx = _media_ctx(tool_name, task_id, source, question, region, route)
    if ctx.extra.get("source_kind") == "skip":
        return
    keyed_record(policy, ctx, result_text, version=ctx.extra.get("source_version"))


# ── registry tables ──────────────────────────────────────────────────────────

# Tools whose dedup runs inside the tool (Form A) — never in the post-execution pass.
KEYED_TOOL_POLICIES: dict[str, ToolDedupPolicy] = {
    "read_file": READ_FILE_POLICY,
    "skill_view": SKILL_VIEW_POLICY,
    "vision_analyze": VISION_POLICY,
    "video_analyze": VIDEO_POLICY,
}

# Form B/C: the unified post-execution pass in _commit_tool_result.
FINGERPRINT_POLICIES: tuple[ToolDedupPolicy, ...] = (
    SearchFilesPolicy(), SkillListPolicy(), SessionSearchPolicy(), TodoPolicy(),
    KanbanShowPolicy(), KanbanListPolicy(), KanbanAttachmentsPolicy(), FeishuDocPolicy(),
    ReadTerminalPolicy(), CatalogPolicy(), WebSearchPolicy(), WebExtractPolicy(), XSearchPolicy(),
)

POLICY_BY_TOOL: dict[str, ToolDedupPolicy] = {}
for _policy in FINGERPRINT_POLICIES:
    for _tool_name in _policy.tool_names:
        POLICY_BY_TOOL[_tool_name] = _policy
