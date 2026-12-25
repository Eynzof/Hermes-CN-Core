"""Turn-boundary completion-report batching + ordering (CN fork P-180, ported from PR #286 P-079).

Completions that arrive while a turn is active accumulate (non-preemptive: an active turn is
never interrupted) and are delivered once at the next turn boundary as ONE ordered state block.
Ordering: ``awaiting_human`` / ``failed`` / ``review_failed`` first, then ``completed``, then
``running``. Entries deduplicate by delegation id (newest state wins); the durable claim/watermark
functions in ``agent.subagents.background`` stay the delivery authority.
"""
from __future__ import annotations

import time
from typing import Any, Iterable, Optional

AWAITING_HUMAN = "awaiting_human"
FAILED = "failed"
REVIEW_FAILED = "review_failed"
COMPLETED = "completed"
RUNNING = "running"

_PRIORITY = {AWAITING_HUMAN: 0, FAILED: 0, REVIEW_FAILED: 0, COMPLETED: 1, RUNNING: 2}
_FAILED_STATUSES = frozenset({"failed", "error", "timeout", "stalled", "interrupted", "unknown", "cancelled"})
_COMPLETED_STATUSES = frozenset({"completed", "success", "done", "ok"})
_RUNNING_STATUSES = frozenset({"running", "stalling", "finalizing", "queued", "starting", "pending"})
_HEADER = (
    "[IMPORTANT: {n} background report(s) for this session. Treat this as ONE ordered state "
    "block and send at most one consolidated user-facing response. If a report does not change "
    "the current conclusion, absorb it silently.]"
)


def event_status(evt: Any) -> str:
    """Normalized report state for ordering (awaiting_human/failed/review_failed/completed/running)."""
    if not isinstance(evt, dict):
        return COMPLETED
    low = str(evt.get("status") or "").strip().lower()
    if evt.get("awaiting_human") or low == AWAITING_HUMAN:
        return AWAITING_HUMAN
    review = str(evt.get("review_state") or evt.get("review_status") or "").strip().lower()
    if evt.get("review_failed") or review in ("failed", "review_failed"):
        return REVIEW_FAILED
    if evt.get("task_failure_notice"):
        return FAILED
    # A batch's own status says "completed" while one child failed; the report still needs attention.
    results = evt.get("results")
    if isinstance(results, list) and results:
        statuses = [str(r.get("status") or "").lower() for r in results if isinstance(r, dict)]
        if any(s in _FAILED_STATUSES for s in statuses):
            return FAILED
        if any(r.get("awaiting_human") for r in results if isinstance(r, dict)):
            return AWAITING_HUMAN
        if any(r.get("review_failed") for r in results if isinstance(r, dict)):
            return REVIEW_FAILED
    if low in _FAILED_STATUSES or (evt.get("error") and low not in _COMPLETED_STATUSES and low not in _RUNNING_STATUSES):
        return FAILED
    if low in _COMPLETED_STATUSES:
        return COMPLETED
    if low in _RUNNING_STATUSES:
        return RUNNING
    if low:
        return FAILED if evt.get("error") else COMPLETED
    return FAILED if evt.get("error") else COMPLETED


def _event_key(evt: Any, fallback: Any = None) -> str:
    if isinstance(evt, dict):
        key = evt.get("delegation_id") or evt.get("id") or evt.get("session_id")
        if key:
            return str(key)
    return str(fallback if fallback is not None else id(evt))


def _pair_event(item: Any) -> Any:
    if isinstance(item, tuple) and item and isinstance(item[0], dict):
        return item[0]
    if isinstance(item, list) and item and isinstance(item[0], dict):
        return item[0]
    return item


def _pair_text(item: Any) -> str:
    if isinstance(item, (tuple, list)):
        for part in item[1:]:
            if isinstance(part, str):
                return part
        return ""
    return ""


def order_events(events: Iterable[Any]) -> list[dict]:
    """Dedupe by delegation id (last state wins) and order by report priority (stable in-group)."""
    by_key: dict[str, tuple[int, dict]] = {}
    order = 0
    for evt in events or ():
        if not isinstance(evt, dict):
            continue
        key = _event_key(evt, order)
        by_key[key] = (order, evt)
        order += 1
    items = list(by_key.values())
    items.sort(key=lambda pair: (_PRIORITY.get(event_status(pair[1]), 1), pair[0]))
    return [evt for _idx, evt in items]


def order_pairs(pairs: Iterable[Any]) -> list[Any]:
    """Same dedupe/order over ``(evt, text[, ...])`` pairs (keeps the pair's trailing fields)."""
    by_key: dict[str, tuple[int, Any]] = {}
    order = 0
    for item in pairs or ():
        evt = _pair_event(item)
        if not isinstance(evt, dict):
            continue
        key = _event_key(evt, order)
        by_key[key] = (order, item)
        order += 1
    items = list(by_key.values())
    items.sort(key=lambda pair: (_PRIORITY.get(event_status(_pair_event(pair[1])), 1), pair[0]))
    return [item for _idx, item in items]


def render_state_block(
    items: Iterable[Any],
    *,
    window_seconds: float = 60.0,
    now: Optional[float] = None,
) -> str:
    """Render ONE ordered state-block text from events or ``(evt, text)`` pairs ("" when none)."""
    pairs = list(items or ())
    if not pairs:
        return ""
    if all(isinstance(p, dict) for p in pairs):
        pairs = [(p, str(p.get("summary") or p.get("error") or p.get("goal") or "")) for p in pairs]
    ordered = order_pairs(pairs)
    lines = [_HEADER.format(n=len(ordered))]
    for item in ordered:
        evt = _pair_event(item)
        text = _pair_text(item) or str(evt.get("summary") or evt.get("error") or evt.get("goal") or "")
        text = " ".join(text.split())
        if len(text) > 1200:
            text = text[:1200] + "…"
        ident = str(evt.get("delegation_id") or evt.get("id") or "")
        prefix = f"- [{event_status(evt)}]"
        if ident:
            prefix += f" {ident}:"
        lines.append(f"{prefix} {text}".rstrip())
    return "\n".join(lines)


class ReportBatcher:
    """Rolling-window collector (non-preemptive: callers deliver only at a turn boundary)."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        try:
            self.window_seconds = max(0.0, float(window_seconds))
        except (TypeError, ValueError):
            self.window_seconds = 60.0
        self._pending: dict[str, tuple[float, Any]] = {}

    def add(self, evt: dict, text: str = "", *, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        self._pending[_event_key(evt)] = (ts, (evt, text))

    def pending_count(self) -> int:
        return len(self._pending)

    def due(self, *, now: Optional[float] = None) -> bool:
        if not self._pending:
            return False
        ts = time.monotonic() if now is None else float(now)
        earliest = min(item[0] for item in self._pending.values())
        return (ts - earliest) >= self.window_seconds

    def take_due(self, *, now: Optional[float] = None) -> list[Any]:
        if not self.due(now=now):
            return []
        return self.flush()

    def flush(self) -> list[Any]:
        items = [pair for _ts, pair in sorted(self._pending.values(), key=lambda v: v[0])]
        self._pending.clear()
        return order_pairs(items)
