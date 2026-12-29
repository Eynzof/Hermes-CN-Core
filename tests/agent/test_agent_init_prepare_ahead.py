"""agent_init: the prepared-compaction auto gate reaches the compressor with its config values."""

from __future__ import annotations

from hermes_cli.config import atomic_config_write, get_config_path


def _agent():
    from run_agent import AIAgent

    return AIAgent(
        api_key="test-key",
        base_url="http://127.0.0.1:9/v1",
        provider="openai",
        model="test/model",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        save_trajectories=False,
    )


def test_agent_init_prepare_ahead_auto_wires_the_compressor_gate():
    atomic_config_write(get_config_path(), {
        "compression": {
            "prepare_ahead": "auto",
            "min_prepare_turns": 3,
            "min_prepare_growth_ratio": 0.25,
            "threshold_tokens": 12000,
        },
    })
    agent = _agent()
    try:
        cc = agent.context_compressor
        assert cc._prepare_ahead_mode == "auto"
        assert cc._prepare_ahead is True
        assert cc._min_prepare_turns == 3
        assert cc._min_prepare_growth_ratio == 0.25
        # "auto" still owns a PreparedCompaction: the gate lives in maybe_prepare/_blocked.
        assert cc.prepared_compaction is not None
    finally:
        agent.close()


def test_agent_init_prepare_ahead_false_attaches_no_prepared_compaction():
    atomic_config_write(get_config_path(), {"compression": {"prepare_ahead": False}})
    agent = _agent()
    try:
        cc = agent.context_compressor
        assert cc._prepare_ahead_mode is False
        assert cc._prepare_ahead is False
        assert cc.prepared_compaction is None
    finally:
        agent.close()
