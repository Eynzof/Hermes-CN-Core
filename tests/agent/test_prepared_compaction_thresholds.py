"""Two-line async compaction thresholds (P-078): soft 0.60 / hard 0.92."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from agent import prepared_compaction as pc
from agent.context_compressor import ContextCompressor


def _compressor(*, prepare_ahead=True, soft=0.60, hard=0.92, no_retrieval=0.85,
                cap=None, threshold=0.50, context=200_000):
    with patch("agent.context_compressor.get_model_context_length", return_value=context):
        cc = ContextCompressor(model="test/model", threshold_percent=threshold, quiet_mode=True,
                               config_context_length=context,
                               prepare_ahead=prepare_ahead, soft_threshold=soft, hard_threshold=hard,
                               soft_threshold_no_retrieval=no_retrieval, threshold_tokens_cap=cap)
        cc.context_length
    return cc


def _agent(*, retrieval=True, enabled=True):
    return SimpleNamespace(
        compression_enabled=enabled, api_mode="chat_completions", _persist_disabled=False,
        valid_tool_names={"session_search"} if retrieval else {"terminal"},
        context_compressor=None,
    )


def test_soft_threshold_with_and_without_retrieval():
    cc = _compressor()
    assert pc.retrieval_available(_agent(retrieval=True)) is True
    assert pc.retrieval_available(_agent(retrieval=False)) is False
    assert pc.effective_soft_tokens(_agent(retrieval=True), cc) == int(200_000 * 0.60)
    assert pc.effective_soft_tokens(_agent(retrieval=False), cc) == int(200_000 * 0.85)


def test_soft_threshold_no_retrieval_clamped_below_hard_minus_margin():
    cc = _compressor(hard=0.60, soft=0.50, no_retrieval=0.85)
    soft = pc.effective_soft_tokens(_agent(retrieval=False), cc)
    hard = int(200_000 * 0.60)
    assert soft <= hard - max(1, int(200_000 * 0.02))


def test_hard_threshold_is_the_sync_trigger_and_threshold_050_does_not_pull_it_down():
    cc = _compressor(prepare_ahead=True, threshold=0.50, context=600_000)
    assert cc.threshold_tokens == int(600_000 * 0.92)
    legacy = _compressor(prepare_ahead=False, threshold=0.50, context=600_000)
    assert legacy.threshold_tokens == int(600_000 * 0.50)


def test_absolute_threshold_tokens_cap_still_lowers_the_sync_trigger():
    cc = _compressor(prepare_ahead=True, cap=123_456)
    assert cc.threshold_tokens == 123_456


def test_maybe_prepare_gate_starts_at_soft_tokens_and_not_below():
    cc = _compressor()
    agent = _agent(retrieval=True)
    state = pc.PreparedCompaction()
    soft = pc.effective_soft_tokens(agent, cc)
    cc.last_prompt_tokens = soft - 1
    assert state._blocked(agent, cc, "tool-batch") is True
    cc.last_prompt_tokens = soft
    assert state._blocked(agent, cc, "tool-batch") is False
    cc.last_prompt_tokens = cc.threshold_tokens  # hard backstop reached, still eligible
    assert state._blocked(agent, cc, "tool-batch") is False


def test_identity_staleness_checks_still_discard_a_mismatched_prepared_summary():
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "first ask"},
                {"role": "assistant", "content": "answer"}]
    window = pc._Window("s1", 0, 2, pc.prefix_identities(messages, 2))
    assert pc._mismatch(window, messages, "s1", 0) is None
    changed = [messages[0], {"role": "user", "content": "different"}, messages[2]]
    miss = pc._mismatch(window, changed, "s1", 0)
    assert miss is not None and miss.code in ("shape_changed", "text_changed", "rewound")
    assert pc._mismatch(window, messages, "other-session", 0).code == "other_session"


def test_auto_mode_requires_turn_and_growth_gates():
    cc = _compressor(prepare_ahead="auto")
    agent = _agent(retrieval=True)
    state = pc.PreparedCompaction()
    soft = pc.effective_soft_tokens(agent, cc)
    cc.last_prompt_tokens = soft
    # turns gate: no completed assistant turn yet
    assert state._blocked(agent, cc, "tool-batch") is True
    cc._assistant_turns_since_compaction = 2
    # growth gate: last compaction at the same prompt size -> below min growth
    cc._last_compaction_prompt_tokens = soft
    assert state._blocked(agent, cc, "tool-batch") is True
    # once the prompt has grown by max(2000, 0.15 * soft) the pass is allowed
    min_growth = max(2000, int(soft * 0.15))
    cc._last_compaction_prompt_tokens = soft - min_growth
    assert state._blocked(agent, cc, "tool-batch") is False
    # explicit true stays unconditional at the soft line
    legacy_true = _compressor(prepare_ahead=True)
    legacy_true.last_prompt_tokens = pc.effective_soft_tokens(agent, legacy_true)
    assert pc.PreparedCompaction()._blocked(agent, legacy_true, "tool-batch") is False
