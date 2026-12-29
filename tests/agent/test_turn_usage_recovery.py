"""Only real provider readings can adjudicate the pending compaction during recovery."""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.chat_completion_helpers import _build_partial_stream_stub
from agent.turn_response_check import check_api_response
from agent.turn_retry_state import TurnRetryState
from agent.turn_usage import collect_response_usage
from tests.agent.test_turn_usage_log_line import _agent


@pytest.fixture
def pending_agent(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    compressor = agent.context_compressor
    compressor.last_prompt_tokens = -1
    compressor.awaiting_real_usage_after_compression = True
    compressor._verify_compaction_cleared_threshold = True
    compressor._provider_omits_usage = False
    try:
        yield agent
    finally:
        agent.close()


def _check(agent, response):
    messages = [{"role": "user", "content": "hello"}]
    retry = TurnRetryState()
    verdict = check_api_response(
        agent, response=response, _retry=retry, thinking_spinner=None, messages=messages,
        api_messages=list(messages), api_kwargs={}, active_system_prompt="", conversation_history=[],
        finish_reason=None, retry_count=0, max_retries=2, compression_attempts=2, max_compression_attempts=3,
        length_continue_retries=0, truncated_response_parts=[], truncated_tool_call_retries=0,
        current_turn_user_idx=0, api_call_count=1, api_request_id="request", api_start_time=time.time(),
        effective_task_id="task", turn_id="turn", _preflight_compression_blocked=True, _last_preflight_pressure=99,
    )
    return verdict, retry


def _assert_still_pending(compressor):
    assert compressor.last_prompt_tokens == -1
    assert compressor.awaiting_real_usage_after_compression is True
    assert compressor._verify_compaction_cleared_threshold is True
    assert compressor._provider_omits_usage is False


@pytest.mark.parametrize("prompt", [0, 41])
def test_invalid_response_only_accounts_for_billed_tokens(pending_agent, monkeypatch, prompt):
    agent = pending_agent
    previous = {"prompt_tokens": 123}
    agent._last_turn_usage, agent._last_prompt_size_tokens = previous, 123
    agent._api_latency_history, agent._api_output_history = [1.5], [10]
    queue, clock, switch = Mock(), Mock(return_value=None), Mock()
    monkeypatch.setattr(agent, "_session_db", Mock())
    monkeypatch.setattr(agent, "_session_db_created", True)
    monkeypatch.setattr("agent.turn_usage.queue_usage", queue)
    monkeypatch.setattr("agent.prompt_cache_clock.record_cache_response", clock)
    monkeypatch.setattr("agent.nous_wire.maybe_switch_wire_after_first_response", switch)
    monkeypatch.setattr("agent.turn_recovery.interruptible_backoff_sleep", lambda *args, **kwargs: None)
    price = Mock(return_value=SimpleNamespace(amount_usd=0.25, status="estimated", source="fixture"))
    monkeypatch.setattr("agent.turn_usage.estimate_usage_cost", price)
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=0, total_tokens=prompt)
    with collect_response_usage(agent) as totals:
        verdict, _ = _check(agent, SimpleNamespace(choices=[], usage=usage))
    assert verdict.action == "continue"
    _assert_still_pending(agent.context_compressor)
    assert verdict.compression_attempts == 2 and verdict._preflight_compression_blocked is True
    assert agent._last_turn_usage == previous and agent._last_prompt_size_tokens == 123
    assert (agent._api_latency_history, agent._api_output_history) == ([1.5], [10])
    clock.assert_not_called()
    switch.assert_not_called()
    assert agent.session_api_calls == totals.calls == price.call_count == queue.call_count == int(prompt > 0)
    assert agent.session_total_tokens == prompt
    if prompt:
        assert totals.usage.total_tokens == prompt and agent.session_estimated_cost_usd == 0.25
        assert queue.call_args.kwargs["input_tokens"] == prompt
        assert queue.call_args.kwargs["estimated_cost_usd"] == 0.25
        assert "prompt_cache_clock" not in queue.call_args.kwargs
    else:
        assert totals.usage is None and agent.session_estimated_cost_usd == 0


def test_usage_less_stream_stub_preserves_pending_compaction_for_continuation(pending_agent):
    agent = pending_agent
    stub = _build_partial_stream_stub("assistant", "partial answer", None, agent.model, None)
    with collect_response_usage(agent) as totals:
        verdict, retry = _check(agent, stub)
    assert verdict.action == "break" and retry.restart_with_length_continuation
    assert agent.session_api_calls == totals.calls == 1
    assert totals.usage is None
    _assert_still_pending(agent.context_compressor)
