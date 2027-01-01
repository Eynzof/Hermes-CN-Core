"""Control flow for the result-dedup policies (Form A keyed, Form B fingerprint helpers).

Policies know what makes their tool's result identifiable; this module owns the shared
decision: config gate → task/bypass checks → lookup → stub, or execute → record.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from tools.result_dedup import (
    CHARS_PER_TOKEN,
    DedupCallContext,
    DedupEntry,
    ToolDedupPolicy,
    bypass_reason,
    get_result_dedup_store,
    load_result_dedup_config,
    web_dedup_enabled,
)

logger = logging.getLogger("tools.result_dedup")


@dataclass(frozen=True, slots=True)
class ToolGate:
    """Resolved switch + thresholds for one policy invocation."""

    enabled: bool
    min_tokens: int
    ttl_s: float | None
    cross_tool: bool


def resolve_gate(policy: ToolDedupPolicy, ctx: DedupCallContext) -> ToolGate:
    """Combine config.yaml, the policy defaults and the policy's own acceptance gate."""
    cfg = load_result_dedup_config()
    disabled = ToolGate(False, 0, None, False)
    if not cfg.enabled or not policy.accepts(ctx):
        return disabled
    tool = cfg.tool(ctx.tool_name)
    if not tool.enabled:
        return disabled
    if tool.min_tokens is not None:
        min_tokens = tool.min_tokens
    elif policy.default_min_tokens is not None:
        min_tokens = policy.default_min_tokens
    else:
        min_tokens = cfg.min_tokens
    ttl_s = policy.ttl_s(ctx)
    if tool.ttl_minutes is not None:
        ttl_s = tool.ttl_minutes * 60.0
    return ToolGate(True, min_tokens, ttl_s, cfg.cross_tool and policy.cross_tool)


def eligible_task(ctx: DedupCallContext) -> str | None:
    """The task key when this call may use dedup at all (None = bypass)."""
    if bypass_reason() is not None:
        return None
    return ctx.task_key


def tokens_of(result: str) -> int:
    return len(result) // CHARS_PER_TOKEN


def lines_of(result: str) -> int:
    return result.count("\n") + 1 if result else 0


# ── Form A: keyed short-circuit ──────────────────────────────────────────────


def keyed_lookup(policy: ToolDedupPolicy, ctx: DedupCallContext) -> str | None:
    """Return the stub when a served entry with the same key and version exists, else None."""
    gate = resolve_gate(policy, ctx)
    task_key = eligible_task(ctx)
    if not gate.enabled or not task_key:
        return None
    key = policy.key(ctx)
    if key is None:
        return None
    version = policy.version(ctx)
    store = get_result_dedup_store()
    entry = store.lookup(task_key, policy.namespace, key, ttl_s=gate.ttl_s, require_served=True)
    if entry is None:
        return None
    if version is not None and entry.meta.get("version") != version:
        return None
    store.bump_hits(task_key, policy.namespace, key)
    store.add_saved_tokens(task_key, entry.tokens)
    logger.debug("result_dedup hit tool=%s namespace=%s seq=%s saved_chars=%s",
                 ctx.tool_name, policy.namespace, entry.seq, entry.chars)
    return policy.stub(ctx, entry, saved_chars=entry.chars)


def keyed_record(policy: ToolDedupPolicy, ctx: DedupCallContext, result: str, *,
                 version: Any = None, meta: dict | None = None,
                 mark_served: bool = True, persisted_path: str | None = None) -> DedupEntry | None:
    """Record a freshly served result for a keyed policy; returns the entry (or None)."""
    gate = resolve_gate(policy, ctx)
    task_key = eligible_task(ctx)
    if not gate.enabled or not task_key or not isinstance(result, str):
        return None
    key = policy.key(ctx)
    if key is None:
        return None
    ctx.result = result
    if version is not None:
        ctx.version = version
    extra = dict(meta or {})
    entry = DedupEntry(
        namespace=policy.namespace,
        key=key,
        digest=policy.digest(ctx),
        content_digest=policy.content_digest(ctx) if gate.cross_tool else "",
        tool=ctx.tool_name,
        lines=lines_of(result),
        chars=len(result),
        tokens=tokens_of(result),
        path=extra.get("path"),
        persisted_path=persisted_path,
        meta={**policy.meta(ctx), **extra},
    )
    if version is None:
        entry.meta.pop("version", None)
    get_result_dedup_store().record(task_key, entry, mark_served=mark_served)
    logger.debug("result_dedup record tool=%s namespace=%s seq=%s chars=%s",
                 ctx.tool_name, policy.namespace, entry.seq, entry.chars)
    return entry


# ── Form B: post-execution fingerprint ───────────────────────────────────────


def fingerprint_hit(policy: ToolDedupPolicy, ctx: DedupCallContext, *,
                    content_digest: str | None = None) -> tuple[DedupEntry, str | None] | None:
    """Compare a fresh result against the entry recorded for its request key.

    Returns ``(entry, persisted_path)`` when the same content was already served in this
    generation (or spilled to a persisted-output file); None means "serve the result".
    """
    gate = resolve_gate(policy, ctx)
    task_key = eligible_task(ctx)
    if not gate.enabled or not task_key or ctx.result is None:
        return None
    key = policy.key(ctx)
    if key is None:
        return None
    store = get_result_dedup_store()
    entry = store.lookup(task_key, policy.namespace, key, ttl_s=gate.ttl_s, require_served=False)
    if entry is not None and entry.generation == store.generation(task_key):
        version = policy.version(ctx)
        same_version = version is None or entry.meta.get("version") == version
        if entry.digest == policy.digest(ctx) and same_version:
            if store.is_served(task_key, policy.namespace, key) or entry.persisted_path:
                store.bump_hits(task_key, policy.namespace, key)
                store.add_saved_tokens(task_key, entry.tokens)
                logger.debug("result_dedup hit tool=%s namespace=%s seq=%s saved_chars=%s",
                             ctx.tool_name, policy.namespace, entry.seq, entry.chars)
                return entry, entry.persisted_path
    if content_digest:
        cross = store.lookup_content(task_key, content_digest, exclude_namespace=policy.namespace)
        if cross is not None:
            store.add_saved_tokens(task_key, cross.tokens)
            logger.debug("result_dedup cross-tool hit tool=%s earlier=%s seq=%s saved_chars=%s",
                         ctx.tool_name, cross.tool or cross.namespace, cross.seq, cross.chars)
            return cross, cross.persisted_path
    return None


def fingerprint_stub(policy: ToolDedupPolicy, ctx: DedupCallContext, entry: DedupEntry,
                     persisted_path: str | None) -> str:
    return policy.stub(ctx, entry, saved_chars=entry.chars, persisted_path=persisted_path)


def fingerprint_record(policy: ToolDedupPolicy, ctx: DedupCallContext, *,
                       persisted_path: str | None = None) -> DedupEntry | None:
    """Record the fresh result under its request key (mark served only when it is inline)."""
    gate = resolve_gate(policy, ctx)
    task_key = eligible_task(ctx)
    if not gate.enabled or not task_key or ctx.result is None:
        return None
    key = policy.key(ctx)
    if key is None:
        return None
    store = get_result_dedup_store()
    meta = dict(policy.meta(ctx))
    entry = DedupEntry(
        namespace=policy.namespace,
        key=key,
        digest=policy.digest(ctx),
        content_digest=policy.content_digest(ctx) if gate.cross_tool else "",
        tool=ctx.tool_name,
        lines=lines_of(ctx.result),
        chars=len(ctx.result),
        tokens=tokens_of(ctx.result),
        path=meta.get("path"),
        persisted_path=persisted_path,
        meta=meta,
    )
    store.record(task_key, entry, mark_served=persisted_path is None)
    logger.debug("result_dedup record tool=%s namespace=%s seq=%s chars=%s persisted=%s",
                 ctx.tool_name, policy.namespace, entry.seq, entry.chars, bool(persisted_path))
    return entry


def web_gate_open(ctx: DedupCallContext) -> bool:
    """Web-class tools follow ``web.cache_enabled`` (a disabled cache disables their dedup)."""
    return web_dedup_enabled()
