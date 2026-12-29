"""Unit tests for tools.tool_output_bound (single bounded-output envelope)."""

from __future__ import annotations

import json
from pathlib import Path

from tools.budget_config import BudgetConfig
from tools.tool_output_bound import (
    bound_tool_messages,
    bound_tool_output,
    executor_bounds_output,
    executor_bounds_scope,
)
from tools.tool_result_storage import extract_persisted_path


def test_fits_budget_unchanged():
    cfg = BudgetConfig(result_tokens=10)  # 40 chars
    content = "x" * 40
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-fits", config=cfg)
    assert res.truncated is False and res.text == content and res.spill_path is None
    assert res.original_chars == 40 and res.original_tokens == 10


def test_oversize_builds_head_tail_envelope_with_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    cfg = BudgetConfig(result_tokens=100, preview_head_tokens=10, preview_tail_tokens=5)
    lines = [f"line-{i:04d} " + ("y" * 40) for i in range(400)]
    content = "\n".join(lines) + "\n"
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-big", config=cfg)
    assert res.truncated is True
    text = res.text
    assert text.startswith("<persisted-output>") and text.endswith("</persisted-output>")
    assert "tokens" in text and "characters" in text and "lines" in text
    assert "Full output saved to: " in text
    assert "--- head (first " in text and "--- tail (last " in text
    assert "omitted between head and tail" in text
    path = extract_persisted_path(text)
    assert path == res.spill_path
    assert Path(path).read_text(encoding="utf-8") == content
    assert res.original_chars == len(content)
    assert res.original_tokens == (len(content) + 3) // 4
    # Head/tail are snapped to line boundaries (no half-line previews). Terminal is
    # tail-weighted: 10+5 tokens of preview become ~30% head / ~70% tail (4/11 tokens).
    head_part = text.split("--- head (first ", 1)[1].split(") ---\n", 1)[1].split("\n--- tail", 1)[0]
    assert head_part.endswith("\n") or len(head_part) <= 18
    tail_part = text.split("--- tail (last ", 1)[1].split(") ---\n", 1)[1].split("\n--- ", 1)[0]
    assert tail_part.endswith("\n") and len(tail_part) <= 44


def test_idempotent_on_existing_envelope():
    cfg = BudgetConfig(result_tokens=1, preview_head_tokens=1, preview_tail_tokens=1)
    existing = "<persisted-output>\nalready bounded\n</persisted-output>"
    res = bound_tool_output(existing, tool_name="terminal", tool_use_id="t-idem", config=cfg)
    assert res.text == existing and res.truncated is False


def test_spill_failure_keeps_envelope_unavailable(monkeypatch):
    monkeypatch.setattr("tools.tool_output_bound._spill_text", lambda *a, **k: None)
    cfg = BudgetConfig(result_tokens=10, preview_head_tokens=2, preview_tail_tokens=2)
    res = bound_tool_output("z" * 500, tool_name="terminal", tool_use_id="t-fail", config=cfg)
    assert res.truncated is True and res.spill_path is None
    assert "<persisted-output>" in res.text
    assert "spill_status=unavailable" in res.text
    assert extract_persisted_path(res.text) is None


def test_preview_covers_whole_text_when_small_overshoot():
    cfg = BudgetConfig(result_tokens=10, preview_head_tokens=5, preview_tail_tokens=5)
    res = bound_tool_output("a" * 39, tool_name="terminal", tool_use_id="t-full", config=cfg,
                            threshold_override=1)
    assert "fits in head+tail preview" in res.text
    assert "a" * 39 in res.text


def test_multimodal_text_part_is_bounded_and_image_kept(monkeypatch):
    monkeypatch.setattr("tools.tool_output_bound._spill_text", lambda *a, **k: None)
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    msgs = [{
        "role": "tool", "tool_call_id": "mm1",
        "content": [{"type": "text", "text": "x" * 20_000}, {"type": "text", "text": "note"}, img],
    }]
    cfg = BudgetConfig(turn_tokens=100, preview_head_tokens=5, preview_tail_tokens=5)
    bound_tool_messages(msgs, env=None, config=cfg)
    assert "<persisted-output>" in msgs[0]["content"][0]["text"]
    assert msgs[0]["content"][1]["text"] == "note"
    assert msgs[0]["content"][2] == img


def test_turn_budget_spills_largest_first_deterministic(monkeypatch):
    monkeypatch.setattr("tools.tool_output_bound._spill_text", lambda *a, **k: None)
    msgs = [
        {"role": "tool", "tool_call_id": "a", "content": "x" * 12_000},
        {"role": "tool", "tool_call_id": "b", "content": "y" * 12_000},
    ]
    cfg = BudgetConfig(turn_tokens=5000, preview_head_tokens=100, preview_tail_tokens=100)
    bound_tool_messages(msgs, env=None, config=cfg)
    assert "<persisted-output>" in msgs[0]["content"]
    assert msgs[1]["content"] == "y" * 12_000


def test_executor_bounds_scope_contextvar():
    assert executor_bounds_output.get() is False
    with executor_bounds_scope():
        assert executor_bounds_output.get() is True
    assert executor_bounds_output.get() is False


def test_pageable_json_is_unwrapped_into_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    raw = "row\n" * 5000
    content = json.dumps({"output": raw, "exit_code": 0, "error": None})
    cfg = BudgetConfig(result_tokens=100, preview_head_tokens=10, preview_tail_tokens=5)
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-json", config=cfg)
    assert res.truncated
    spill = Path(res.spill_path).read_text(encoding="utf-8")
    assert raw in spill and "<tool-result-metadata>" in spill


def test_terminal_preview_is_tail_weighted_while_others_keep_500_300(monkeypatch, tmp_path):
    """Terminal logs carry their verdict at the tail (BUILD SUCCESS/FAILURE, test summary):
    the same preview budget shifts ~30% head / ~70% tail; other tools keep the default split."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    lines = [f"[INFO] line {i:04d} " + ("x" * 80) for i in range(400)]
    lines.append("BUILD SUCCESS - 12 tests passed, 0 failed")
    content = "\n".join(lines) + "\n"
    cfg = BudgetConfig(result_tokens=100, preview_head_tokens=500, preview_tail_tokens=300)

    term = bound_tool_output(content, tool_name="terminal", tool_use_id="t-tail", config=cfg)
    text = term.text
    head_part = text.split("--- head (first ", 1)[1].split(") ---\n", 1)[1].split("\n--- tail", 1)[0]
    tail_part = text.split("--- tail (last ", 1)[1].split(") ---\n", 1)[1].split("\n--- ", 1)[0]
    # Total preview budget 800 tokens = 3200 chars -> head 960, tail 2240.
    assert len(head_part) <= 960
    assert len(tail_part) <= 2240
    assert len(tail_part) > len(head_part) * 2
    assert "BUILD SUCCESS" in tail_part

    other = bound_tool_output(content, tool_name="generic_tool", tool_use_id="t-other", config=cfg)
    otext = other.text
    ohead = otext.split("--- head (first ", 1)[1].split(") ---\n", 1)[1].split("\n--- tail", 1)[0]
    otail = otext.split("--- tail (last ", 1)[1].split(") ---\n", 1)[1].split("\n--- ", 1)[0]
    assert len(ohead) > len(otail)  # 500/300 head-heavy default unchanged


def test_legacy_preview_size_tail_zero_stays_head_only(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    content = "\n".join(f"line {i} " + ("x" * 60) for i in range(200)) + "\n"
    cfg = BudgetConfig(result_tokens=100, preview_head_tokens=20, preview_tail_tokens=0)
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-legacy", config=cfg)
    assert "--- head (first " in res.text
    assert "--- tail (last " not in res.text
