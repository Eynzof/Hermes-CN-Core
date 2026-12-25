"""ContextCompressor: prepared-compaction ``prepare_ahead`` mode and its auto-gate counters."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agent.context_compressor import ContextCompressor


def _make(**kwargs) -> ContextCompressor:
    with patch("agent.context_compressor.get_model_context_length", return_value=100000):
        c = ContextCompressor(model="test/model", quiet_mode=True, **kwargs)
        _ = c.context_length  # resolve while the window probe is mocked
        return c


def test_context_compressor_prepare_ahead_auto_mode_state():
    c = _make(prepare_ahead="auto", min_prepare_turns=3, min_prepare_growth_ratio=0.25)
    assert c._prepare_ahead_mode == "auto"
    assert c._prepare_ahead is True
    assert c._min_prepare_turns == 3
    assert c._min_prepare_growth_ratio == 0.25
    assert c._last_compaction_prompt_tokens == 0
    assert c._assistant_turns_since_compaction == 0


@pytest.mark.parametrize(
    ("raw", "mode"),
    [(True, True), ("yes", True), (False, False), ("off", False), ("auto", "auto")],
)
def test_context_compressor_prepare_ahead_mode_normalization(raw, mode):
    c = _make(prepare_ahead=raw)
    assert c._prepare_ahead_mode == mode
    # Only an explicit false-ish value disables the prepared pass.
    assert c._prepare_ahead is (mode is not False)


def test_context_compressor_update_from_response_counts_assistant_turns():
    c = _make(prepare_ahead="auto")
    c.update_from_response({"prompt_tokens": 1200, "completion_tokens": 10, "total_tokens": 1210})
    c.update_from_response({"prompt_tokens": 1300, "completion_tokens": 10, "total_tokens": 1310})
    assert c._assistant_turns_since_compaction == 2
    assert c.last_prompt_tokens == 1300
