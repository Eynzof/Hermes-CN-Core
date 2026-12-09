"""P-096: AIAgent reports coarse turn phases through ``phase_callback``.

The streaming path must report ``connecting`` -> ``waiting_first_token`` ->
``streaming`` in that order, once each, and an absent or failing callback
must never break the call.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _chunk(content=None, reasoning_content=None, finish_reason=None, model=None):
    delta = SimpleNamespace(
        content=content, tool_calls=None, reasoning_content=reasoning_content, reasoning=None
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish_reason)],
        model=model,
        usage=None,
    )


def _agent():
    from run_agent import AIAgent

    agent = AIAgent(
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        model="test/model",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
    )
    agent.api_mode = "chat_completions"
    agent._interrupt_requested = False
    return agent


def test_phase_callback_defaults_to_none_and_emit_is_noop():
    agent = _agent()
    assert agent.phase_callback is None
    agent._emit_phase("connecting", model="m")  # must not raise


def test_emit_phase_drops_none_fields_and_swallows_errors():
    agent = _agent()
    seen = []
    agent.phase_callback = lambda phase, info: seen.append((phase, info))
    agent._emit_phase("retrying", attempt=2, reason=None, retry_in_s=3.0)
    assert seen == [("retrying", {"attempt": 2, "retry_in_s": 3.0})]

    def boom(*_a):
        raise RuntimeError("consumer bug")

    agent.phase_callback = boom
    agent._emit_phase("connecting")  # swallowed


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_streaming_call_reports_phases_in_order(mock_close, mock_create):
    chunks = [
        _chunk(reasoning_content="thinking"),
        _chunk(content="Hi"),
        _chunk(content="!", finish_reason="stop", model="test/model"),
    ]
    client = MagicMock()
    client.chat.completions.create.return_value = iter(chunks)
    mock_create.return_value = client

    agent = _agent()
    phases = []
    agent.phase_callback = lambda phase, info: phases.append(phase)

    response = agent._interruptible_streaming_api_call({})

    assert response.choices[0].message.content == "Hi!"
    assert phases == ["connecting", "waiting_first_token", "streaming"]
