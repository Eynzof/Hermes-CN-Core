"""Compact patch-result payloads and display-only full-diff side-channel.

Models receive compact line-range summaries (``changed_lines``, e.g. ``L42-L58 (+4/-2)``)
per ``file_tools.patch_diff_mode`` (``compact`` | ``full`` | ``range``), while UI
consumers (Desktop ``inline_diff``, CLI ``extract_edit_diff``, and ``TurnSummaryCollector``)
receive the full unified diff and exact line counts through a per-call ContextVar
side-channel that never enters model messages.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
from typing import Any

from tools.builtin.files.models import count_unified_diff_lines, summarize_unified_diff

_VALID_PATCH_DIFF_MODES = frozenset({"compact", "full", "range"})
_MAX_COMPACT_DIFF_CHARS = 400

_patch_display_capture: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "patch_display_capture", default=None,
)


@contextlib.contextmanager
def patch_display_capture_scope():
    """Bind a per-call capture dict so ``patch_tool`` can pass full diff metadata to UI callbacks."""
    slot: dict[str, Any] = {}
    token = _patch_display_capture.set(slot)
    try:
        yield slot
    finally:
        _patch_display_capture.reset(token)


def record_patch_display_diff(diff: str) -> None:
    """Store the pre-compaction unified diff in the active capture slot, if any."""
    slot = _patch_display_capture.get()
    if slot is None or not isinstance(diff, str) or not diff.strip():
        return
    added, removed = count_unified_diff_lines(diff)
    slot["diff"] = diff
    if added or removed:
        slot["lines_added"] = added
        slot["lines_removed"] = removed


def patch_diff_mode() -> str:
    """Resolve ``file_tools.patch_diff_mode``: ``compact`` (default) | ``full`` | ``range``."""
    try:
        from hermes_cli.config import load_config_readonly  # health: allow PLC0415 -- leaf helper defers config import until patch_tool runs

        section = (load_config_readonly() or {}).get("file_tools")
        raw = section.get("patch_diff_mode", "compact") if isinstance(section, dict) else "compact"
        mode = str(raw or "compact").strip().lower()
        return mode if mode in _VALID_PATCH_DIFF_MODES else "compact"
    except Exception:  # health: allow BLE001 -- unreadable config keeps the compact default
        return "compact"


def compact_patch_payload(result_dict: dict[str, Any], *, call_mode: str) -> None:
    """Rewrite a serialized patch result dict in place per ``file_tools.patch_diff_mode``.

    Records the untouched full unified diff into the active side-channel capture slot first
    so Desktop ``inline_diff`` and ``turn_summary`` keep exact diffs and line counts.
    """
    diff = result_dict.get("diff")
    if not isinstance(diff, str) or not diff:
        return
    record_patch_display_diff(diff)
    changed = result_dict.get("changed_lines")
    if not isinstance(changed, str) or not changed:
        summary, _ = summarize_unified_diff(diff)
        if summary:
            result_dict["changed_lines"] = summary
            changed = summary
    mode = patch_diff_mode()
    if mode == "full":
        return
    if mode == "range":
        result_dict.pop("diff", None)
        return
    # compact mode
    if call_mode == "patch":
        if len(diff) > _MAX_COMPACT_DIFF_CHARS:
            result_dict["diff"] = diff[:_MAX_COMPACT_DIFF_CHARS].rstrip() + "\n… (diff truncated; see changed_lines)"
        return
    if result_dict.get("note"):
        _summary, snippet = summarize_unified_diff(diff)
        bounded = snippet or diff
        if len(bounded) > _MAX_COMPACT_DIFF_CHARS:
            bounded = bounded[:_MAX_COMPACT_DIFF_CHARS].rstrip() + "…"
        result_dict["diff"] = bounded
        return
    if changed:
        result_dict.pop("diff", None)
        return
    if len(diff) > _MAX_COMPACT_DIFF_CHARS:
        result_dict["diff"] = diff[:_MAX_COMPACT_DIFF_CHARS].rstrip() + "…"


def enrich_patch_display_result(tool_name: str, result: Any, captured: dict[str, Any] | None) -> Any:
    """Return a display-only copy of a ``patch`` result with the full unified diff restored.

    Model messages keep the compact *result* string untouched; UI callbacks (``inline_diff``,
    ``tool_complete_callback``, ``TurnSummaryCollector``) receive the enriched copy.
    """
    if tool_name != "patch" or not captured or not captured.get("diff") or not isinstance(result, str):
        return result
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return result
    if not isinstance(data, dict) or data.get("error"):
        return result
    enriched = dict(data)
    enriched["diff"] = captured["diff"]
    if "lines_added" in captured:
        enriched["lines_added"] = captured["lines_added"]
    if "lines_removed" in captured:
        enriched["lines_removed"] = captured["lines_removed"]
    return json.dumps(enriched, ensure_ascii=False)


__all__ = [
    "compact_patch_payload",
    "enrich_patch_display_result",
    "patch_diff_mode",
    "patch_display_capture_scope",
    "record_patch_display_diff",
]
