"""[CN-fork] P-112: per-API-call stats for the current turn.

Records one small entry per model API attempt (success or failure) on the
agent: time to first streamed chunk, total duration, output tokens, how many
times the stream dropped, and — for failures — only the classified error
reason (``FailoverReason`` value) and HTTP status. Never the error text,
request or response.

The TUI gateway resets the list when a turn starts and ships it in
``message.complete.turn_usage.calls`` together with ``base_url``; the Desktop
matches ``base_url`` against its relay allowlist *locally* and uploads only
hourly aggregates (relay id × normalized model) when the user has relay
benchmarking enabled.

Everything here is best-effort: any failure is swallowed so accounting can
never break a turn.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

MAX_CALLS_PER_TURN = 200

_CALLS = "_cn_call_stats"
_FIRST_CHUNK = "_cn_call_first_chunk_at"
_DROPS = "_cn_call_stream_drops"


def reset_turn(agent: Any) -> None:
    try:
        setattr(agent, _CALLS, [])
        setattr(agent, _FIRST_CHUNK, None)
        setattr(agent, _DROPS, 0)
    except Exception:
        pass


def note_first_chunk(agent: Any, at: float) -> None:
    """First streamed chunk of the current attempt (first one wins)."""
    try:
        if getattr(agent, _FIRST_CHUNK, None) is None:
            setattr(agent, _FIRST_CHUNK, float(at))
    except Exception:
        pass


def note_stream_drop(agent: Any) -> None:
    """The stream died mid-flight (retried drop or partial-stream stub).

    The next attempt's first chunk is measured again from the call start,
    so TTFT reflects what the user waited for.
    """
    try:
        setattr(agent, _DROPS, int(getattr(agent, _DROPS, 0) or 0) + 1)
        setattr(agent, _FIRST_CHUNK, None)
    except Exception:
        pass


def _ms(value: Optional[float]) -> Optional[int]:
    if value is None:
        return None
    try:
        ms = int(round(float(value) * 1000))
    except (TypeError, ValueError):
        return None
    return ms if 0 <= ms < 24 * 3600 * 1000 else None


def record_call(
    agent: Any,
    *,
    ok: bool,
    started_at: Optional[float],
    ended_at: Optional[float],
    reason: Optional[str] = None,
    status_code: Optional[int] = None,
    output_tokens: Optional[int] = None,
    finish_reason: Optional[str] = None,
) -> None:
    try:
        calls = getattr(agent, _CALLS, None)
        if not isinstance(calls, list):
            calls = []
            setattr(agent, _CALLS, calls)
        first = getattr(agent, _FIRST_CHUNK, None)
        entry: Dict[str, Any] = {
            "ok": bool(ok),
            "duration_ms": _ms((ended_at - started_at) if started_at and ended_at else None),
            "ttft_ms": _ms((first - started_at) if first and started_at and first >= started_at else None),
            "stream_drops": int(getattr(agent, _DROPS, 0) or 0),
        }
        if output_tokens is not None:
            try:
                entry["output_tokens"] = max(0, int(output_tokens))
            except (TypeError, ValueError):
                pass
        if finish_reason:
            entry["finish_reason"] = str(finish_reason)[:32]
        if not ok:
            entry["reason"] = str(reason or "unknown")[:48]
            if isinstance(status_code, int):
                entry["status_code"] = status_code
        if len(calls) < MAX_CALLS_PER_TURN:
            calls.append(entry)
        setattr(agent, _FIRST_CHUNK, None)
        setattr(agent, _DROPS, 0)
    except Exception:
        pass


def turn_calls(agent: Any) -> List[Dict[str, Any]]:
    calls = getattr(agent, _CALLS, None)
    return [dict(c) for c in calls] if isinstance(calls, list) else []


def output_tokens_from_usage_summary(summary: Any) -> Optional[int]:
    if not isinstance(summary, dict):
        return None
    for key in ("output_tokens", "completion_tokens", "output"):
        value = summary.get(key)
        if isinstance(value, (int, float)):
            return int(value)
    return None
