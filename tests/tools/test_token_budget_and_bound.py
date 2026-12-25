"""Behavior-contract tests for unified token-budgeted tool output (P-160).

Covers:
- tools/budget_config.py token authority, desktop-calibrated defaults (12K result / 48K turn /
  8K MCP / skill_view default exemption), per_tool overrides (0 = pinned), legacy char args,
  and window scaling.
- agent/token_budget.py load_token_budget precedence: token_budget > legacy keys > window defaults.
- tools/tool_output_bound.py unified <persisted-output> head+tail envelope, terminal 30/70
  weighting, spill_status=unavailable fallback without raising, turn-level bounding, and
  executor_bounds_scope ownership.
- tools/spill_safety.py + tools/results.py::_write_to_spillover private permissions, anti-symlink
  guarantees, and retained byte-for-byte readback verification.
- tools/results.py::_head_tail_preview extended to non-command oversized text results.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest


class TestBudgetConfigTokenAuthority:
    def test_desktop_calibrated_defaults_and_skill_view_exemption(self):
        from tools.budget_config import (
            DEFAULT_BUDGET,
            DEFAULT_MCP_RESULT_TOKENS,
            DEFAULT_RESULT_TOKENS,
            DEFAULT_TURN_TOKENS,
            BudgetConfig,
        )

        assert DEFAULT_RESULT_TOKENS == 12_000
        assert DEFAULT_TURN_TOKENS == 48_000
        assert DEFAULT_MCP_RESULT_TOKENS < DEFAULT_RESULT_TOKENS
        # Built-in skills must not be truncated by the default result threshold.
        assert DEFAULT_BUDGET.resolve_token_budget("skill_view") >= 24_000
        assert DEFAULT_BUDGET.resolve_token_budget("read_file") == float("inf")
        # per_tool 0 disables capping for that tool; explicit positive tightens it.
        custom = BudgetConfig(result_tokens=2_000, per_tool={"custom_tool": 0, "skill_view": 1_500})
        assert custom.resolve_token_budget("custom_tool") == float("inf")
        assert custom.resolve_token_budget("skill_view") == 1_500

    def test_legacy_char_constructor_args_still_work(self):
        from tools.budget_config import BudgetConfig

        cfg = BudgetConfig(default_result_size=16_000, turn_budget=32_000, preview_size=1_200)
        assert cfg.result_tokens == 4_000
        assert cfg.turn_tokens == 8_000
        assert cfg.preview_head_tokens == 300
        assert cfg.preview_tail_tokens == 0


class TestLoadTokenBudgetPrecedence:
    def test_explicit_token_budget_wins_over_legacy_keys(self, tmp_path, monkeypatch):
        from agent.token_budget import load_token_budget

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            "tool_output:\n"
            "  max_bytes: 60000\n"
            "tool_budget:\n"
            "  mcp_result_size_chars: 40000\n"
            "token_budget:\n"
            "  result_tokens: 2000\n"
            "  turn_tokens: 8000\n"
            "  mcp_result_tokens: 1500\n"
            "  per_tool:\n"
            "    terminal: 3000\n",
            encoding="utf-8",
        )
        cfg = load_token_budget(200_000)
        assert cfg.result_tokens == 2_000
        assert cfg.turn_tokens == 8_000
        assert cfg.mcp_result_tokens == 1_500
        assert cfg.resolve_token_budget("terminal") == 3_000
        # Default skill_view protection survives when user overrides a different tool.
        assert cfg.resolve_token_budget("skill_view") >= 24_000

    def test_legacy_tool_output_max_bytes_used_when_token_budget_unset(self, tmp_path, monkeypatch):
        from agent.token_budget import load_token_budget

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            "tool_output:\n  max_bytes: 20000\n",
            encoding="utf-8",
        )
        cfg = load_token_budget(200_000)
        assert cfg.result_tokens == 5_000


class TestToolOutputBoundEnvelope:
    def test_unified_envelope_has_token_counts_head_tail_and_archive(self, tmp_path, monkeypatch):
        from tools.budget_config import BudgetConfig
        from tools.tool_output_bound import bound_tool_output

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        body = "HEAD_LINE_0\n" + "".join(f"middle line {i}\n" for i in range(600)) + "TAIL_VERDICT_OK\n"
        cfg = BudgetConfig(result_tokens=200, preview_head_tokens=80, preview_tail_tokens=80)
        res = bound_tool_output(body, tool_name="web_extract", tool_use_id="tc_bound_1", config=cfg)

        assert res.truncated is True
        assert res.spill_path is not None
        assert Path(res.spill_path).read_text(encoding="utf-8") == body
        assert "<persisted-output>" in res.text
        assert "tokens," in res.text
        assert "HEAD_LINE_0" in res.text
        assert "TAIL_VERDICT_OK" in res.text
        assert "--- head" in res.text
        assert "--- tail" in res.text
        assert "omitted between head and tail" in res.text

    def test_terminal_reweights_preview_to_favor_tail(self, tmp_path, monkeypatch):
        from tools.budget_config import BudgetConfig
        from tools.tool_output_bound import bound_tool_output

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        body = ("H" * 100 + "\n") * 200 + ("T" * 100 + "\n") * 200
        cfg = BudgetConfig(result_tokens=200, preview_head_tokens=500, preview_tail_tokens=100)
        res = bound_tool_output(body, tool_name="terminal", tool_use_id="tc_term_weight", config=cfg)

        assert res.truncated is True
        head_body = res.text.split("--- head", 1)[1].split("---\n", 1)[1].split("\n--- tail", 1)[0]
        tail_body = res.text.split("--- tail", 1)[1].split("---\n", 1)[1].split("\n--- ", 1)[0]
        assert len(tail_body) > len(head_body)

    def test_spill_failure_keeps_envelope_and_never_raises(self, tmp_path, monkeypatch):
        import tools.results as trs
        from tools.budget_config import BudgetConfig
        from tools.tool_output_bound import bound_tool_output

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(trs, "_write_to_spillover", lambda *a, **k: None)
        body = "HEADER\n" + ("filler line\n" * 400) + "FOOTER\n"
        cfg = BudgetConfig(result_tokens=200, preview_head_tokens=80, preview_tail_tokens=80)
        res = bound_tool_output(body, tool_name="web_search", tool_use_id="tc_spill_fail", config=cfg)

        assert res.truncated is True
        assert res.spill_path is None
        assert "<persisted-output>" in res.text
        assert "spill_status=unavailable" in res.text
        assert "HEADER" in res.text and "FOOTER" in res.text

    def test_executor_bounds_scope_is_reentrant_and_resets(self):
        from tools.tool_output_bound import executor_bounds_output, executor_bounds_scope

        assert executor_bounds_output.get() is False
        with executor_bounds_scope():
            assert executor_bounds_output.get() is True
        assert executor_bounds_output.get() is False

    def test_head_tail_preview_extends_to_non_command_results(self):
        from tools.results import _Pageable, _head_tail_preview

        text = "FIRST_LINE\n" + ("body row\n" * 500) + "FINAL_LINE\n"
        page = _Pageable(text=text, lead="", trail="", command_output=False)
        res = _head_tail_preview(page, max_chars=1_200)
        assert res is not None
        preview, has_more = res
        assert has_more is True
        assert "FIRST_LINE" in preview
        assert "FINAL_LINE" in preview


class TestSpillSafetyAndReadback:
    @pytest.mark.platforms("posix")
    def test_spillover_uses_private_perms_refuses_symlink_and_verifies_readback(self, tmp_path, monkeypatch):
        from tools.results import _write_to_spillover, get_spillover_dir
        from tools.spill_safety import ensure_spill_dir, write_text_exclusive

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        spill_dir = get_spillover_dir()
        ensure_spill_dir(spill_dir, private=True)
        assert stat.S_IMODE(os.lstat(spill_dir).st_mode) == 0o700

        victim = tmp_path / "victim.txt"
        victim.write_text("original-secret", encoding="utf-8")
        link = spill_dir / "linked.txt"
        os.symlink(victim, link)

        # Exclusive non-overwrite refuses the symlink and leaves victim untouched.
        with pytest.raises(OSError):
            write_text_exclusive(link, "injected", private=True, overwrite=False)
        assert victim.read_text(encoding="utf-8") == "original-secret"

        # _write_to_spillover unlinks the symlink (not victim), writes 0o600, and verifies bytes.
        saved = _write_to_spillover("safe payload", "linked.txt")
        assert saved is not None
        assert victim.read_text(encoding="utf-8") == "original-secret"
        assert not os.path.islink(saved)
        assert stat.S_IMODE(os.lstat(saved).st_mode) == 0o600

        # Retained byte-for-byte readback check rejects corrupted writes.
        real_read_bytes = Path.read_bytes

        def corrupt_read(self):
            if self.name == "corrupt.txt":
                return b"CORRUPTED_BYTES!"
            return real_read_bytes(self)

        with patch.object(Path, "read_bytes", corrupt_read):
            assert _write_to_spillover("expected payload", "corrupt.txt") is None
        assert not (spill_dir / "corrupt.txt").exists()

    def test_bound_tool_messages_enforces_turn_tokens(self, tmp_path, monkeypatch):
        from tools.budget_config import BudgetConfig
        from tools.tool_output_bound import bound_tool_messages

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        msgs = [
            {"role": "tool", "tool_call_id": "tc_a", "content": "a\n" * 2_000},
            {"role": "tool", "tool_call_id": "tc_b", "content": "small"},
        ]
        cfg = BudgetConfig(result_tokens=2_000, turn_tokens=400, preview_head_tokens=50, preview_tail_tokens=50)
        bound_tool_messages(msgs, config=cfg)
        assert "<persisted-output>" in msgs[0]["content"]
        assert msgs[1]["content"] == "small"
