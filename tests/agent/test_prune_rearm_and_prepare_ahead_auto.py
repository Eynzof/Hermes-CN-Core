"""Proactive prune rearm runway & prepare_ahead='auto' contract (P-082 / P-107).

Verifies:
1. ``compression.proactive_prune_rearm_tokens`` defaults to 0 (trigger size,
   preserving interactive prefix caching) and overrides the regrowth runway
   when explicitly configured.
2. ``compression.prepare_ahead`` supports three states (``"auto"`` / ``True`` /
   ``False``), with ``min_prepare_turns``, ``min_prepare_growth_ratio``, and
   observation counters on ``PreparedCompaction`` — while keeping 1.0's 50%
   threshold & ``PREPARE_BAND_RATIO`` (never replacing it with a 92% hard line).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from agent import prepared_compaction as pc
from agent.context_compressor import ContextCompressor


def _compressor(**kwargs):
    context = kwargs.pop("context", 200_000)
    with patch("agent.context_compressor.get_model_context_length", return_value=context):
        cc = ContextCompressor(
            model="test/model",
            threshold_percent=kwargs.pop("threshold_percent", 0.50),
            quiet_mode=True,
            config_context_length=context,
            **kwargs,
        )
        _ = cc.context_length
    return cc


def _agent(*, enabled: bool = True):
    return SimpleNamespace(
        compression_enabled=enabled,
        api_mode="chat_completions",
        _persist_disabled=False,
        platform="cli",
    )


def test_config_defaults_carry_rearm_and_prepare_ahead_auto_knobs():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from hermes_cli.observability.shared_metrics_prepared_compaction import prepare_ahead_state

    comp = DEFAULT_CONFIG["compression"]
    assert comp["proactive_prune_rearm_tokens"] == 0
    assert comp["prepare_ahead"] == "auto"
    assert comp["min_prepare_turns"] == 2
    assert comp["min_prepare_growth_ratio"] == 0.15
    assert prepare_ahead_state({"compression": {"prepare_ahead": "auto"}}) == "on"
    assert prepare_ahead_state({"compression": {"prepare_ahead": False}}) == "off"


def test_proactive_prune_rearm_tokens_overrides_regrowth_runway():
    # Build a history with two bulky old tool results and a small tail.
    big = "x" * 24_000
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": big},
        {"role": "assistant", "content": "done1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "done2"},
    ]

    cc_default = _compressor(
        proactive_prune_tokens=40_000,
        proactive_prune_min_result_chars=1_000,
        proactive_prune_min_reclaim_tokens=1_000,
        proactive_prune_rearm_tokens=0,
        protect_first_n=1,
        protect_last_n=2,
    )
    pruned_default, n_default = cc_default.prune_tool_results_only(messages, current_tokens=50_000)
    assert n_default >= 1 and pruned_default is not messages

    cc_short = _compressor(
        proactive_prune_tokens=40_000,
        proactive_prune_min_result_chars=1_000,
        proactive_prune_min_reclaim_tokens=1_000,
        proactive_prune_rearm_tokens=8_000,
        protect_first_n=1,
        protect_last_n=2,
    )
    pruned_short, n_short = cc_short.prune_tool_results_only(messages, current_tokens=50_000)
    assert n_short >= 1 and pruned_short is not messages
    # Default runway waits for trigger size (40K); explicit 8K rearm sets a much shorter runway.
    assert cc_short._proactive_prune_rearm_tokens < cc_default._proactive_prune_rearm_tokens
    assert cc_default._proactive_prune_rearm_tokens - cc_short._proactive_prune_rearm_tokens >= 25_000


def test_prepare_ahead_auto_keeps_10_threshold_and_enforces_turn_and_growth_gates():
    cc = _compressor(
        prepare_ahead="auto",
        min_prepare_turns=2,
        min_prepare_growth_ratio=0.15,
        threshold_percent=0.50,
        context=600_000,
    )
    cc_off = _compressor(prepare_ahead=False, threshold_percent=0.50, context=600_000)
    # 1.0's 50% threshold is preserved — never silently replaced with a 92% hard line.
    assert cc.threshold_tokens == 300_000 == cc_off.threshold_tokens

    agent = _agent()
    state = pc.PreparedCompaction()
    band_floor = int(cc.threshold_tokens * (1 - pc.PREPARE_BAND_RATIO))
    cc.last_prompt_tokens = band_floor

    # Turns gate: fewer than min_prepare_turns assistant turns since compaction -> blocked.
    assert state._blocked(agent, cc, "tool-batch") is True
    cc.update_from_response({"prompt_tokens": band_floor, "completion_tokens": 10})
    assert state._blocked(agent, cc, "tool-batch") is True
    cc.update_from_response({"prompt_tokens": band_floor, "completion_tokens": 10})
    assert state._blocked(agent, cc, "tool-batch") is False

    # Growth gate: right after compaction at the same token count, must regrow by >= max(2000, 15% * band_floor).
    cc._last_compaction_prompt_tokens = band_floor
    assert state._blocked(agent, cc, "tool-batch") is True
    min_growth = max(2000, int(band_floor * 0.15))
    cc._last_compaction_prompt_tokens = band_floor - min_growth
    assert state._blocked(agent, cc, "tool-batch") is False

    # Explicit True stays unconditional at band_floor.
    cc_true = _compressor(prepare_ahead=True, threshold_percent=0.50, context=600_000)
    cc_true.last_prompt_tokens = band_floor
    assert pc.PreparedCompaction()._blocked(agent, cc_true, "tool-batch") is False

    # Observation counters exist on PreparedCompaction.
    snap = state.snapshot()
    assert set(snap) >= {"started", "completed", "cancelled", "failed", "spliced", "skipped_busy", "wasted_tokens"}
