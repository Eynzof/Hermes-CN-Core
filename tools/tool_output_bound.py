"""Single bounded tool-output envelope (head + tail + metadata + recoverable archive).

Every oversized tool result — terminal, execute_code, MCP, browser, hook context —
leaves through :func:`bound_tool_output` and shares one ``<persisted-output>``
shape: original token/char/line counts, the archive path, a recovery line, a
line-snapped head, a line-snapped tail and the omitted count.  The full text is
written through the lossless spill machinery (private perms on the host side);
a spill-write failure keeps the same envelope with ``spill_status=unavailable``
and never raises.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.model_metadata import CHARS_PER_TOKEN
from tools.budget_config import DEFAULT_BUDGET, BudgetConfig

logger = logging.getLogger(__name__)

_BUDGET_TOOL_NAME = "__budget_enforcement__"
# True while a tool executes under the agent executor, which owns the single
# bounded-output envelope. Direct handler calls (tests, CLI helpers) keep the
# terminal collector's own project-config cap.
executor_bounds_output: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "executor_bounds_output", default=False
)


@contextlib.contextmanager
def executor_bounds_scope():
    token = executor_bounds_output.set(True)
    try:
        yield
    finally:
        executor_bounds_output.reset(token)


@dataclass(frozen=True)
class BoundResult:
    text: str
    truncated: bool
    spill_path: str | None
    original_chars: int
    original_lines: int
    original_tokens: int


def _count_lines(text: str) -> int:
    return text.count("\n") + 1 if text else 0


def _tokens_for_chars(chars: int) -> int:
    cpt = CHARS_PER_TOKEN or 4
    return max(1, math.ceil(chars / cpt))


def _chars_for_tokens(tokens: float) -> int:
    if tokens == float("inf"):
        return 1 << 60
    return max(0, int(tokens) * int(CHARS_PER_TOKEN or 4))


def _snap_head(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    last_nl = text.rfind("\n", 0, max_chars)
    if last_nl > max_chars // 2:
        return text[: last_nl + 1]
    return text[:max_chars]


def _snap_tail(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    slice_ = text[-max_chars:]
    first_nl = slice_.find("\n")
    if 0 <= first_nl < len(slice_) - 1:
        return slice_[first_nl + 1:]
    return slice_


def _build_envelope(text: str, path: str | None, *, config: BudgetConfig, source: str = "tool",
                    tool_name: str = "", exit_code: int | None = None,
                    tail_source: str | None = None) -> str:
    original_chars = len(text)
    original_lines = _count_lines(text)
    original_tokens = _tokens_for_chars(original_chars)
    head_budget = int(config.preview_head_tokens) * int(CHARS_PER_TOKEN or 4)
    tail_budget = int(config.preview_tail_tokens) * int(CHARS_PER_TOKEN or 4)
    # Terminal logs (Maven/pytest/cargo) put boilerplate in the head and the verdict
    # (BUILD SUCCESS/FAILURE, test summary, traceback) in the tail: re-weight the SAME
    # total preview budget ~30% head / ~70% tail. Legacy preview_size (tail=0) stays head-only.
    if tool_name == "terminal" and head_budget > 0 and tail_budget > 0 and head_budget > tail_budget:
        total_budget = head_budget + tail_budget
        head_budget = int(total_budget * 0.3)
        tail_budget = total_budget - head_budget
    parts = ["<persisted-output>"]
    size_part = f"{original_tokens:,} tokens, {original_chars:,} characters, {original_lines:,} lines"
    if exit_code is not None:
        parts.append(f"This tool result was too large ({size_part}, exit_code={exit_code}).")
    else:
        parts.append(f"This tool result was too large ({size_part}).")
    if path:
        parts.append(f"Full output saved to: {path}")
        parent = str(Path(path).parent)
        recovery = (
            f'Recovery: read_file(path="{path}", offset=1, limit=200) or '
            f'search_files(pattern="...", path="{parent}");\n'
            "do NOT re-request the same data from the tool — the archive is kept while this session's "
            "transcript references it. If it is missing, inspect the current state before retrying."
        )
        parts.append(recovery)
    else:
        parts.append("Full output could not be saved: spill write failed (spill_status=unavailable).")
        parts.append(
            "Recovery: inspect the current state before retrying and, if the omitted data is needed, "
            "re-run only a narrower query instead of re-requesting the same payload."
        )
    if head_budget <= 0 and tail_budget <= 0:
        parts.append(f"--- {original_chars:,} chars / {original_lines:,} lines omitted (preview disabled) ---")
    elif original_chars <= head_budget + tail_budget:
        parts.append(f"--- full content ({original_chars:,} chars; fits in head+tail preview) ---")
        parts.append(text)
    else:
        head = _snap_head(text, head_budget)
        tail = _snap_tail(tail_source if tail_source is not None else text, tail_budget)
        if tail_source is None and head and tail and len(head) + len(tail) >= len(text):
            parts.append(f"--- full content ({original_chars:,} chars; fits in head+tail preview) ---")
            parts.append(text)
        else:
            omitted_chars = max(0, original_chars - len(head) - len(tail))
            omitted_lines = max(
                0,
                original_lines - head.count("\n") - tail.count("\n"),
            )
            parts.append(f"--- head (first {len(head):,} chars) ---")
            parts.append(head)
            if tail:
                parts.append(f"--- tail (last {len(tail):,} chars) ---")
                parts.append(tail)
            parts.append(
                f"--- {omitted_lines:,} lines / {omitted_chars:,} chars omitted between head and tail ---"
            )
    parts.append("</persisted-output>")
    return "\n".join(parts)


def _spill_text(text: str, tool_use_id: str, env, spill_dir_override: str | os.PathLike | None = None) -> str | None:
    """Persist *text* losslessly and return the readable path, or None on failure."""
    from tools import tool_result_storage as trs

    filename = trs._safe_result_filename(tool_use_id)
    try:
        hosted_path = trs._persist_hosted(text, tool_use_id, env)
        if hosted_path is not None:
            return hosted_path or None
        if spill_dir_override is not None:
            try:
                from tools.spill_safety import ensure_spill_dir, write_text_exclusive
                spill_dir = ensure_spill_dir(Path(spill_dir_override), private=True)
                path = spill_dir / filename
                data = text.encode("utf-8", errors="replace")
                write_text_exclusive(path, text, private=True, overwrite=True, errors="replace")
                if os.stat(path).st_size != len(data):
                    raise OSError("spill write is not lossless")
                return str(path)
            except Exception as exc:  # health: allow BLE001 -- spill write failure returns None; the envelope reports it (never raises)
                logger.warning("Spill write failed for %s: %s", filename, exc)
                return None
        host_path = trs._write_to_spillover(text, filename)
        if trs._is_host_side_env(env):
            return host_path
        visible = trs._sandbox_visible_spillover_path(host_path, env) if host_path else None
        if visible is not None:
            return visible
        remote_path = f"{trs._resolve_storage_dir(env)}/{filename}"
        try:
            if trs._write_to_sandbox(text, remote_path, env):
                return remote_path
        except Exception as exc:  # health: allow BLE001 -- sandbox write is best-effort; the envelope reports it unavailable
            logger.warning("Sandbox write failed for %s: %s", tool_use_id, exc)
    except Exception as exc:  # health: allow BLE001 -- the spill pipeline never raises into a tool result
        logger.warning("Spill write failed for %s: %s", tool_use_id, exc)
    return None


def _terminal_envelope_fields(content: str, tool_name: str) -> tuple[str, int | None, str | None, str | None]:
    """(persist_input, exit_code, tail_source, reusable_archive) for a terminal JSON result.

    Trailing non-JSON advisory text after `}` is folded into a metadata field
    BEFORE the text so it neither breaks `_pageable_text`'s `json.loads` nor
    monopolizes the tail preview. All metadata fields and the spill archive
    still receive the full result content.
    """
    if tool_name != "terminal" and not content.lstrip().startswith("{"):
        return content, None, None, None
    from agent.tool_result_json import leading_json_object
    parsed = leading_json_object(content)
    if parsed is None:
        return content, None, None, None
    payload, _start, end = parsed
    exit_code = payload.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        exit_code = None
    inner_output = payload.get("output")
    tail_source = inner_output if isinstance(inner_output, str) and inner_output else None
    trailing = content[end:].strip()
    persist_input = content
    if trailing:
        merged = dict(payload)
        merged["_note"] = f"{merged['_note']}\n{trailing}" if merged.get("_note") else trailing
        persist_input = json.dumps(merged, ensure_ascii=False)
    reusable = payload.get("full_output_path")
    if tool_name != "terminal" or not isinstance(reusable, str) or not reusable:
        return persist_input, exit_code, tail_source, None
    try:
        return persist_input, exit_code, tail_source, (reusable if Path(reusable).is_file() else None)
    except OSError:
        return persist_input, exit_code, tail_source, None


def bound_tool_output(
    content: str,
    *,
    tool_name: str,
    tool_use_id: str,
    env=None,
    config: BudgetConfig | None = None,
    threshold_override: float | None = None,
    source: str = "tool",
    spill_dir: str | os.PathLike | None = None,
) -> BoundResult:
    """Bound one tool result according to *config*; never raises on spill failure."""
    if not isinstance(content, str):
        content = "" if content is None else str(content)
    config = config or DEFAULT_BUDGET
    original_chars = len(content)
    original_lines = _count_lines(content)
    original_tokens = _tokens_for_chars(original_chars)
    unchanged = BoundResult(content, False, None, original_chars, original_lines, original_tokens)
    if "<persisted-output>" in content:
        return unchanged

    if threshold_override is None:
        budget_tokens = config.resolve_token_budget(tool_name)
        if budget_tokens == float("inf") or budget_tokens <= 0:
            return unchanged
        budget_chars = _chars_for_tokens(budget_tokens)
        if original_chars <= budget_chars:
            return unchanged
    else:
        if threshold_override == float("inf"):
            return unchanged
        budget_chars = _chars_for_tokens(max(0, threshold_override))
        if (threshold_override > 0 and original_chars <= budget_chars) or (
                threshold_override == 0 and original_chars == 0):
            return unchanged

    from tools.tool_result_storage import _pageable_text

    persist_input, exit_code, tail_source, reusable_archive = _terminal_envelope_fields(content, tool_name)
    persisted_text = _pageable_text(persist_input)
    spill_path: str | None = reusable_archive
    if spill_path is None:
        try:
            spill_path = _spill_text(persisted_text, tool_use_id, env, spill_dir)
        except Exception as exc:  # health: allow BLE001 -- the envelope is still built when the spill failed
            logger.warning("bound_tool_output spill failed for %s: %s", tool_use_id, exc)
            spill_path = None
    envelope = _build_envelope(persisted_text, spill_path, config=config, source=source,
                               tool_name=tool_name, exit_code=exit_code, tail_source=tail_source)
    return BoundResult(
        text=envelope,
        truncated=True,
        spill_path=spill_path,
        original_chars=len(persisted_text),
        original_lines=_count_lines(persisted_text),
        original_tokens=_tokens_for_chars(len(persisted_text)),
    )


def _content_text_size(content: Any) -> int:
    if isinstance(content, list):
        return sum(
            len(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return len(content or "")


def _bound_part_list(parts: list, *, tool_use_id: str, env, config: BudgetConfig) -> tuple[list, int]:
    texts = [
        (i, p["text"])
        for i, p in enumerate(parts)
        if isinstance(p, dict) and p.get("type") == "text"
        and isinstance(p.get("text"), str) and "<persisted-output>" not in p["text"]
    ]
    if not texts:
        return parts, 0
    idx, text = max(texts, key=lambda item: len(item[1]))
    bounded = bound_tool_output(
        text, tool_name=_BUDGET_TOOL_NAME, tool_use_id=f"{tool_use_id}_part{idx}",
        env=env, config=config, threshold_override=0,
    )
    if not bounded.truncated or bounded.text == text:
        return parts, 0
    replacement = {**parts[idx], "text": bounded.text}
    return [*parts[:idx], replacement, *parts[idx + 1:]], len(text) - len(bounded.text)


def bound_tool_messages(
    tool_messages: list[dict], *, env=None, config: BudgetConfig | None = None,
) -> list[dict]:
    """Bound a turn's tool-result batch to ``config.turn_tokens``; mutates in place."""
    config = config or DEFAULT_BUDGET
    turn_tokens = config.turn_tokens
    if turn_tokens <= 0:
        return tool_messages
    limit_chars = _chars_for_tokens(turn_tokens)
    sizes = [_content_text_size(msg.get("content", "")) for msg in tool_messages]
    total_size = sum(sizes)
    if total_size <= limit_chars:
        return tool_messages
    candidates = [
        (i, size)
        for i, size in enumerate(sizes)
        if isinstance(tool_messages[i].get("content"), list)
        or "<persisted-output>" not in str(tool_messages[i].get("content", ""))
    ]
    for idx, size in sorted(candidates, key=lambda item: (-item[1], item[0])):
        if total_size <= limit_chars:
            break
        content = tool_messages[idx].get("content")
        tool_use_id = tool_messages[idx].get("tool_call_id", f"budget_{idx}")
        if isinstance(content, list):
            parts, saved = _bound_part_list(content, tool_use_id=tool_use_id, env=env, config=config)
            if saved:
                total_size -= saved
                tool_messages[idx]["content"] = parts
            continue
        bounded = bound_tool_output(
            content if isinstance(content, str) else str(content or ""),
            tool_name=_BUDGET_TOOL_NAME, tool_use_id=tool_use_id, env=env, config=config,
            threshold_override=0,
        )
        # The over-budget result is always replaced by the envelope (the old turn-budget
        # contract: the raw payload leaves the context even when the envelope's fixed
        # recovery scaffolding is longer than a tiny payload).
        if bounded.truncated and bounded.text != content:
            total_size += len(bounded.text) - size
            tool_messages[idx]["content"] = bounded.text
    return tool_messages


__all__ = [
    "BoundResult",
    "bound_tool_messages",
    "bound_tool_output",
    "executor_bounds_output",
    "executor_bounds_scope",
]
