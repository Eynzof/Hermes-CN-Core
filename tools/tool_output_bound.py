"""Single bounded tool-output envelope (head + tail + metadata + recoverable archive).

Every oversized tool result — terminal, execute_code, MCP, browser, hook context —
leaves through :func:`bound_tool_output` and shares one ``<persisted-output>``
shape: original token/char/line counts, the archive path, a recovery line, a
line-snapped head, a line-snapped tail and the omitted count. The full text is
written through the lossless spill machinery (private perms on the host side,
with byte-for-byte readback verification); a spill-write failure keeps the same
envelope with ``spill_status=unavailable`` and never raises.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.budget_config import DEFAULT_BUDGET, BudgetConfig
from tools.spill_safety import ensure_spill_dir, write_bytes_exclusive

# Same rough estimate as agent.model_metadata.CHARS_PER_TOKEN; kept local so
# tools.terminal_tool -> tools.tool_output_bound stays free of heavy agent.model_metadata imports.
CHARS_PER_TOKEN = 4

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


def _preview_budgets(config: BudgetConfig, tool_name: str) -> tuple[int, int]:
    cpt = int(CHARS_PER_TOKEN or 4)
    head_budget = int(config.preview_head_tokens) * cpt
    tail_budget = int(config.preview_tail_tokens) * cpt
    # Terminal logs (Maven/pytest/cargo) put boilerplate in the head and the verdict
    # (BUILD SUCCESS/FAILURE, test summary, traceback) in the tail: re-weight the SAME
    # total preview budget ~30% head / ~70% tail. Legacy preview_size (tail=0) stays head-only.
    if tool_name == "terminal" and head_budget > 0 and tail_budget > 0 and head_budget > tail_budget:
        total_budget = head_budget + tail_budget
        head_budget = int(total_budget * 0.3)
        tail_budget = total_budget - head_budget
    return head_budget, tail_budget


def _append_preview_body(
    parts: list[str],
    preview_text: str,
    *,
    lead: str,
    head_budget: int,
    tail_budget: int,
    original_chars: int,
    original_lines: int,
) -> None:
    if head_budget <= 0 and tail_budget <= 0:
        parts.append(f"--- {original_chars:,} chars / {original_lines:,} lines omitted (preview disabled) ---")
        return
    if len(preview_text) <= head_budget + tail_budget:
        parts.append(f"--- full content ({original_chars:,} chars; fits in head+tail preview) ---")
        parts.append(f"{lead}{preview_text}")
        return
    # Keep lead metadata (exit_code, name, truncation_note) intact at the front of head
    # while snapping head/tail over the actual text (never trailing dict/list metadata).
    effective_head_budget = max(0, head_budget - len(lead)) if lead else head_budget
    if lead and effective_head_budget < min(200, len(preview_text)):
        effective_head_budget = min(len(preview_text), max(head_budget, 200))
    head = _snap_head(preview_text, effective_head_budget)
    tail = _snap_tail(preview_text, tail_budget)
    if head and tail and len(head) + len(tail) >= len(preview_text):
        parts.append(f"--- full content ({original_chars:,} chars; fits in head+tail preview) ---")
        parts.append(f"{lead}{preview_text}")
        return
    omitted_chars = max(0, len(preview_text) - len(head) - len(tail))
    text_lines = _count_lines(preview_text)
    omitted_lines = max(0, text_lines - head.count("\n") - tail.count("\n"))
    head_display = f"{lead}{head}"
    parts.append(f"--- head (first {len(head_display):,} chars) ---")
    parts.append(head_display)
    if tail:
        parts.append(f"--- tail (last {len(tail):,} chars) ---")
        parts.append(tail)
    parts.append(
        f"--- {omitted_lines:,} lines / {omitted_chars:,} chars omitted between head and tail ---"
    )


def _build_envelope(
    full_text: str,
    path: str | None,
    *,
    config: BudgetConfig,
    tool_name: str = "",
    lead: str = "",
    body_text: str | None = None,
) -> str:
    original_chars = len(full_text)
    original_lines = _count_lines(full_text)
    original_tokens = _tokens_for_chars(original_chars)
    head_budget, tail_budget = _preview_budgets(config, tool_name)
    parts = ["<persisted-output>"]
    parts.append(
        f"This tool result was too large ({original_tokens:,} tokens, {original_chars:,} characters, "
        f"{original_lines:,} lines)."
    )
    if path:
        parts.append(f"Full output saved to: {path}")
        parent = str(Path(path).parent)
        parts.append(
            f'Recovery: read_file(path="{path}", offset=1, limit=200) or '
            f'search_files(pattern="...", path="{parent}");\n'
            "do NOT re-request the same data from the tool — the archive is kept while this session's "
            "transcript references it. If it is missing, inspect the current state before retrying."
        )
    else:
        parts.append("Full output could not be saved: spill write failed (spill_status=unavailable).")
        parts.append(
            "Recovery: inspect the current state before retrying and, if the omitted data is needed, "
            "re-run only a narrower query instead of re-requesting the same payload."
        )
    preview_source = full_text if body_text is None else body_text
    _append_preview_body(
        parts,
        preview_source,
        lead=lead,
        head_budget=head_budget,
        tail_budget=tail_budget,
        original_chars=original_chars,
        original_lines=original_lines,
    )
    parts.append("</persisted-output>")
    return "\n".join(parts)


def _spill_to_override_dir(text: str, filename: str, spill_dir_override: str | os.PathLike) -> str | None:
    try:
        spill_dir = ensure_spill_dir(Path(spill_dir_override), private=True)
        path = spill_dir / filename
        data = text.encode("utf-8", errors="replace")
        write_bytes_exclusive(path, data, private=True, overwrite=True)
        if os.stat(path).st_size != len(data) or path.read_bytes() != data:
            try:
                path.unlink()
            except OSError:
                pass
            raise OSError("spill write is not lossless")
        return str(path)
    except Exception as exc:  # health: allow BLE001 -- spill failure returns None; envelope reports it
        logger.warning("Spill write failed for %s: %s", filename, exc)
        return None


def _spill_text(
    text: str,
    tool_use_id: str,
    env,
    spill_dir_override: str | os.PathLike | None = None,
) -> str | None:
    """Persist *text* losslessly and return the readable path, or None on failure."""
    from tools import results as trs  # health: allow PLC0415 -- breaks tools.results <-> tools.tool_output_bound cycle

    filename = trs._safe_result_filename(tool_use_id)
    try:
        hosted_path = trs._persist_hosted(text, tool_use_id, env)
        if hosted_path is not None:
            return hosted_path or None
        if spill_dir_override is not None:
            return _spill_to_override_dir(text, filename, spill_dir_override)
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
        except Exception as exc:  # health: allow BLE001 -- sandbox write is best-effort
            logger.warning("Sandbox write failed for %s: %s", tool_use_id, exc)
    except Exception as exc:  # health: allow BLE001 -- spill pipeline never raises into a tool result
        logger.warning("Spill write failed for %s: %s", tool_use_id, exc)
    return None


def _exceeds_budget(
    original_chars: int,
    *,
    tool_name: str,
    config: BudgetConfig,
    threshold_override: float | None,
) -> bool:
    if threshold_override is None:
        budget_tokens = config.resolve_token_budget(tool_name)
        if budget_tokens == float("inf") or budget_tokens <= 0:
            return False
        return original_chars > _chars_for_tokens(budget_tokens)
    if threshold_override == float("inf"):
        return False
    budget_chars = _chars_for_tokens(max(0, threshold_override))
    if threshold_override > 0:
        return original_chars > budget_chars
    return original_chars > 0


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
    del source  # reserved for callers passing provenance labels
    if not isinstance(content, str):
        content = "" if content is None else str(content)
    config = config or DEFAULT_BUDGET
    original_chars = len(content)
    original_lines = _count_lines(content)
    original_tokens = _tokens_for_chars(original_chars)
    unchanged = BoundResult(content, False, None, original_chars, original_lines, original_tokens)
    if "<persisted-output>" in content:
        return unchanged
    if not _exceeds_budget(original_chars, tool_name=tool_name, config=config, threshold_override=threshold_override):
        return unchanged

    from tools.results import _pageable_text  # health: allow PLC0415 -- breaks tools.results <-> tools.tool_output_bound cycle

    page = _pageable_text(content)
    persisted_text = page.content
    spill_path: str | None = None
    try:
        spill_path = _spill_text(persisted_text, tool_use_id, env, spill_dir)
    except Exception as exc:  # health: allow BLE001 -- envelope is still built when spill failed
        logger.warning("bound_tool_output spill failed for %s: %s", tool_use_id, exc)
        spill_path = None
    envelope = _build_envelope(
        persisted_text,
        spill_path,
        config=config,
        tool_name=tool_name,
        lead=page.lead,
        body_text=page.text,
    )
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
        if isinstance(p, dict)
        and p.get("type") == "text"
        and isinstance(p.get("text"), str)
        and "<persisted-output>" not in p["text"]
    ]
    if not texts:
        return parts, 0
    idx, text = max(texts, key=lambda item: len(item[1]))
    bounded = bound_tool_output(
        text,
        tool_name=_BUDGET_TOOL_NAME,
        tool_use_id=f"{tool_use_id}_part{idx}",
        env=env,
        config=config,
        threshold_override=0,
    )
    if not bounded.truncated or bounded.text == text:
        return parts, 0
    replacement = {**parts[idx], "text": bounded.text}
    return [*parts[:idx], replacement, *parts[idx + 1:]], len(text) - len(bounded.text)


def bound_tool_messages(
    tool_messages: list[dict],
    *,
    env=None,
    config: BudgetConfig | None = None,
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
            tool_name=_BUDGET_TOOL_NAME,
            tool_use_id=tool_use_id,
            env=env,
            config=config,
            threshold_override=0,
        )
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
