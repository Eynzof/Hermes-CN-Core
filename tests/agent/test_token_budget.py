"""Unit tests for agent.token_budget / tools.budget_config token authority."""

from __future__ import annotations

from pathlib import Path

from agent.token_budget import load_token_budget
from tools.budget_config import (
    DEFAULT_BUDGET,
    BudgetConfig,
    budget_for_context_window,
)


def _write_cfg(tmp_path: Path, monkeypatch, text: str) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")


def test_defaults_are_token_native():
    cfg = DEFAULT_BUDGET
    assert cfg.result_tokens == 2000
    assert cfg.turn_tokens == 8000
    assert cfg.preview_head_tokens == 500
    assert cfg.preview_tail_tokens == 300
    assert cfg.mcp_result_tokens == 2000
    assert cfg.resolve_token_budget("read_file") == float("inf")
    assert cfg.resolve_threshold("read_file") == float("inf")
    assert cfg.resolve_token_budget("some_tool") == 2000
    assert cfg.resolve_threshold("some_tool") == 8000


def test_window_scaling_is_cap_and_floor():
    small = budget_for_context_window(32_000)
    assert (small.result_tokens, small.turn_tokens) == (1000, 4000)
    mid = budget_for_context_window(128_000)
    assert (mid.result_tokens, mid.turn_tokens) == (1280, 6400)
    large = budget_for_context_window(200_000)
    assert large.result_tokens >= mid.result_tokens and large.turn_tokens >= mid.turn_tokens
    huge = budget_for_context_window(1_000_000)
    # Large windows (>=128K) lift the cap ceiling to 8K result / 24K turn tokens.
    assert (huge.result_tokens, huge.turn_tokens) == (8_000, 24_000)
    assert budget_for_context_window(None) is DEFAULT_BUDGET


def test_explicit_token_budget_keys_win(tmp_path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, (
        "token_budget:\n"
        "  result_tokens: 1234\n"
        "  turn_tokens: 4321\n"
        "  preview_head_tokens: 111\n"
        "  preview_tail_tokens: 22\n"
        "  mcp_result_tokens: 555\n"
        "  capture_bytes: 999999\n"
        "  per_tool:\n"
        "    terminal: 2500\n"
        "    read_file: 0\n"
    ))
    cfg = load_token_budget(128_000)
    assert cfg.result_tokens == 1234
    assert cfg.turn_tokens == 4321
    assert cfg.preview_head_tokens == 111
    assert cfg.preview_tail_tokens == 22
    assert cfg.mcp_result_tokens == 555
    assert cfg.capture_bytes == 999999
    assert cfg.resolve_token_budget("terminal") == 2500
    assert cfg.resolve_token_budget("read_file") == float("inf")
    assert cfg.resolve_token_budget("mcp_x") == 555


def test_explicit_zero_disables_result_cap(tmp_path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, "token_budget:\n  result_tokens: 0\n")
    cfg = load_token_budget(128_000)
    assert cfg.result_tokens == 0
    assert cfg.resolve_token_budget("terminal") == float("inf")


def test_legacy_mcp_chars_override_converted(tmp_path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, "tool_budget:\n  mcp_result_size_chars: 30000\n")
    cfg = load_token_budget(128_000)
    assert cfg.mcp_result_tokens == 7500
    assert cfg.resolve_threshold("mcp_anything") == 30000


def test_legacy_tool_output_max_bytes_override_converted(tmp_path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, "tool_output:\n  max_bytes: 20000\n")
    cfg = load_token_budget(None)
    assert cfg.result_tokens == 5000
    assert cfg.resolve_threshold("terminal") == 20000


def test_token_budget_wins_over_legacy(tmp_path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, (
        "tool_budget:\n  mcp_result_size_chars: 30000\n"
        "token_budget:\n  mcp_result_tokens: 1000\n"
    ))
    cfg = load_token_budget(128_000)
    assert cfg.mcp_result_tokens == 1000
    assert cfg.resolve_threshold("mcp_x") == 4000


def test_custom_budget_legacy_char_constructor_still_works():
    cfg = BudgetConfig(turn_budget=32_000, tool_overrides={"my_tool": 42})
    assert cfg.turn_tokens == 8000
    assert cfg.resolve_threshold("my_tool") == 42
