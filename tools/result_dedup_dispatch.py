"""Post-execution result-dedup pass (Form B fingerprint + Form C cross-tool content).

Called from ``agent/tool_executor.py::_commit_tool_result`` after the guardrail/mutation
observers and before ``maybe_persist_tool_result``. One pass covers every registry and inline
tool in the policy table, so the tools themselves carry no cache code.

Flow for one result:

1. skip when dedup is off, the tool has no fingerprint policy, the task is missing, or the call
   is a bypass (background review, programmatic execute_code RPC / kernel).
2. skip errors, refusals, timeouts, multimodal envelopes, existing stubs and results below the
   minimum token threshold.
3. compare the result digest against the entry recorded for the same request key (and, when
   enabled, against same-generation content digests recorded by other read-only tools). A hit
   returns the stub; the full result never enters the context a second time.
4. no hit → the returned :class:`DedupPlan` records the entry AFTER persistence ran, so a
   result that was replaced by a ``<persisted-output>`` preview is stored with its spillover
   path and later hits point at that file instead of claiming the body is in context.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from tools.result_dedup import (
    DedupCallContext,
    is_dedup_stub,
    is_error_result,
    result_payload_text,
)
from tools.result_dedup_engine import (
    eligible_task,
    fingerprint_hit,
    fingerprint_record,
    fingerprint_stub,
    resolve_gate,
    tokens_of,
)
from tools.result_dedup_policies import POLICY_BY_TOOL

logger = logging.getLogger("tools.result_dedup")


@dataclass(slots=True)
class DedupPlan:
    """Outcome of the pre-persist pass: a stub to swap in, or a post-persist record hook."""

    replacement: str | None = None
    _finalize: Callable[[Any], None] | None = None

    def finalize(self, persisted_result: Any) -> None:
        """Complete the record step once the result's persisted form is known."""
        if self._finalize is not None:
            self._finalize(persisted_result)


def will_persist(result: str, tool_name: str, budget: Any) -> bool:
    """Mirror of ``maybe_persist_tool_result``'s threshold decision (characters)."""
    if budget is None:
        return False
    try:
        threshold = budget.resolve_threshold(tool_name)
    except Exception:  # health: allow BLE001 -- an unreadable budget skips the persistence hint
        logger.debug("result_dedup budget resolve failed for %s", tool_name, exc_info=True)
        return False
    if threshold == float("inf"):
        return False
    return not (threshold > 0 and len(result) <= threshold)


def _persisted_path_of(persisted_result: Any) -> str | None:
    if not isinstance(persisted_result, str):
        return None
    try:
        from tools.tool_result_storage import extract_persisted_path
        return extract_persisted_path(persisted_result)
    except Exception:  # health: allow BLE001 -- missing helper means "not persisted"
        logger.debug("persisted path extraction failed", exc_info=True)
        return None


def _record_finalizer(policy, ctx: DedupCallContext) -> Callable[[Any], None]:
    def _finalize(persisted_result: Any) -> None:
        path = _persisted_path_of(persisted_result)
        fingerprint_record(policy, ctx, persisted_path=path)

    return _finalize


def maybe_dedup_tool_result(*, tool_name: str, args: dict | None, task_id: str | None,
                            result: Any, budget: Any = None, is_error: bool = False) -> DedupPlan | None:
    """Plan the dedup step for one committed tool result, or None to leave it untouched."""
    policy = POLICY_BY_TOOL.get(tool_name)
    if policy is None or isinstance(result, dict) or is_error:
        return None
    if not isinstance(result, str) or is_dedup_stub(result) or is_error_result(result):
        return None
    ctx = DedupCallContext(tool_name=tool_name, args=dict(args or {}), task_id=task_id,
                           result=result_payload_text(result))
    gate = resolve_gate(policy, ctx)
    if not gate.enabled or eligible_task(ctx) is None:
        return None
    if tokens_of(ctx.result or "") < gate.min_tokens or not policy.recordable(ctx):
        return None
    content_digest = policy.content_digest(ctx) if gate.cross_tool else None
    hit = fingerprint_hit(policy, ctx, content_digest=content_digest)
    if hit is not None:
        entry, persisted_path = hit
        return DedupPlan(replacement=fingerprint_stub(policy, ctx, entry, persisted_path))
    return DedupPlan(replacement=None, _finalize=_record_finalizer(policy, ctx))
