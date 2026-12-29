"""IM viewers can mirror a reply, but only delivery to chat makes a partial answer final."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import Platform
from gateway.run_turn_runner import _NoStreamConsumer
from gateway.session_authority import SessionAuthority
from gateway.session_events import SessionEvents
from tests.gateway.test_local_viewer_events_turn import _delta_cb, _turn
from tui_gateway.stream_segments import TurnSegments


def _observed_turn(platform=Platform.WHATSAPP):
    events = SessionEvents()
    events.turn_segments = (1, TurnSegments())
    live = SimpleNamespace(event_stream=events)
    turn = _turn(platform, [], live=live)
    del turn._publish_execution
    authority = object.__new__(SessionAuthority)
    authority.sessions = {"s": live}
    authority.executing = {"s": 1}
    turn._approval_owner = (authority, "s", 1)
    return turn, events


def test_unobserved_im_skips_replay_and_tts_does_not_count_as_chat():
    turn, stream = _observed_turn()
    spoken = []
    turn._ctx.streaming_tts_consumer_holder[0] = SimpleNamespace(on_delta=spoken.append)
    delta = _delta_cb(turn)
    with pytest.raises(_NoStreamConsumer):
        delta("unobserved")
    assert spoken == ["unobserved"]
    assert stream.sequence == 0
    frames = []
    stream.observers.add(frames.append)
    with pytest.raises(_NoStreamConsumer):
        delta("seen")
    payload = frames[-1]["params"]["payload"]
    assert (payload["text"], payload["attempt"], payload["offset"]) == ("seen", 1, 0)


def chunk(text, finish=None, tool_calls=None):
    delta = SimpleNamespace(content=text, tool_calls=tool_calls, reasoning_content=None, reasoning=None)
    return SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish)],
                           model=None, usage=None)


@pytest.mark.parametrize("watch_first", [True, False])
def test_observed_im_stream_drop_retries_full_request_without_sending_stub(monkeypatch, watch_first):
    from run_agent import AIAgent
    from tui_gateway.contracts import registry

    def interrupted():
        yield chunk("\n半🌙")
        yield chunk("\n")
        yield chunk("截")
        if not watch_first:
            stream.observers.add(frames.append)
        raise ConnectionError("dropped before final answer")

    client = MagicMock()
    client.chat.completions.create.side_effect = [
        interrupted(), iter([chunk("\n完整"), chunk("\n答复"), chunk(None, "stop")]),
    ]
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    monkeypatch.setattr("agent.chat_completion_helpers._wait_stream_retry_backoff", lambda *_: None)
    monkeypatch.setattr(AIAgent, "_create_request_openai_client", lambda *a, **kw: client)
    monkeypatch.setattr(AIAgent, "_close_request_openai_client", lambda *a, **kw: None)
    turn, stream = _observed_turn()
    frames = []
    if watch_first:
        stream.observers.add(frames.append)
    agent = AIAgent(api_key="test", base_url="http://127.0.0.1:1/v1", model="test/model",
                    quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.api_mode = "chat_completions"
    agent.stream_delta_callback = _delta_cb(turn)
    response = agent._interruptible_streaming_api_call({})
    assert client.chat.completions.create.call_count == 2
    assert response.choices[0].message.content.strip() == "完整\n答复"
    assert not agent._current_streamed_assistant_text
    params = [f["params"] for f in frames if f["params"]["type"] == "message.delta"]
    assert [p["seq"] for p in params] == sorted({p["seq"] for p in params})
    payloads = [p["payload"] for p in params]
    for payload in payloads:
        registry.check_payload("message.delta", payload)
    first = [(1, 0, "半🌙"), (1, 3, "\n"), (1, 4, "截")] if watch_first else []
    attempt = 2 if watch_first else 1
    assert [(p["attempt"], p["offset"], p["text"]) for p in payloads] == [
        *first, (attempt, 0, "完整"), (attempt, 2, "\n答复"),
    ]
    assert len({(p["turn_id"], p["segment"]) for p in payloads}) == 1


def test_im_consumer_acceptance_is_independent_of_observer_failure(monkeypatch):
    turn, stream = _observed_turn()
    turn._ctx._status_thread_metadata = None
    turn._ctx.event_message_id = None
    turn._runner.config = SimpleNamespace(streaming=SimpleNamespace(enabled_for=lambda _: True))
    turn._runner._delivery_adapter_for = lambda _: SimpleNamespace(SUPPORTS_MESSAGE_EDITING=True)
    turn._runner._build_stream_consumer_config = lambda *args, **kwargs: (object(), None)
    consumer = MagicMock()
    monkeypatch.setattr("gateway.stream_consumer.GatewayStreamConsumer", lambda **kw: consumer)
    stream.observers.add(lambda frame: None)
    turn._publish_execution = MagicMock(side_effect=RuntimeError("observer down"))
    delta = _delta_cb(turn)
    delta("delivered")
    consumer.on_delta.assert_called_once_with("delivered")
    consumer.on_delta.return_value = False
    with pytest.raises(_NoStreamConsumer):
        delta("declined")
    consumer.on_delta.side_effect = OSError("sink closed")
    with pytest.raises(_NoStreamConsumer):
        delta("dropped")


def _run_observed_conversation(monkeypatch, platform, responses):
    """Exercise the real request loop and provider stream reader across model responses."""
    from gateway.config import StreamingConfig
    from gateway.stream_consumer import StreamConsumerConfig
    from run_agent import AIAgent

    turn, stream = _observed_turn(platform)
    frames = []
    stream.observers.add(frames.append)
    if platform == Platform.TELEGRAM:
        turn._ctx._status_thread_metadata = turn._ctx.event_message_id = None
        turn._runner.config = SimpleNamespace(streaming=StreamingConfig(enabled=True))
        turn._runner._delivery_adapter_for = lambda _: SimpleNamespace(platform=platform, SUPPORTS_MESSAGE_EDITING=True)
        turn._runner._build_stream_consumer_config = lambda *args, **kwargs: (StreamConsumerConfig(), None)
    client = MagicMock()
    client.chat.completions.create.side_effect = [iter(response) for response in responses]
    tool = {"type": "function", "function": {"name": "read_file", "description": "Read notes",
                                             "parameters": {"type": "object"}}}
    monkeypatch.setattr("tools.schemas.get_tool_definitions", lambda *a, **kw: [tool])
    monkeypatch.setattr("tools.calls.handle_function_call", lambda *a, **kw: '{"content":"notes"}')
    monkeypatch.setattr(AIAgent, "_create_request_openai_client", lambda *a, **kw: client)
    monkeypatch.setattr(AIAgent, "_close_request_openai_client", lambda *a, **kw: None)
    agent = AIAgent(api_key="test", base_url="http://127.0.0.1:1/v1", model="test/model",
                    platform=platform.value, quiet_mode=True, skip_context_files=True, skip_memory=True,
                    max_iterations=3)
    agent.api_mode = "chat_completions"
    agent._cached_system_prompt = "Answer the question."
    agent.compression_enabled = agent.save_trajectories = False
    agent.stream_delta_callback = _delta_cb(turn)
    consumer = turn._ctx.stream_consumer_holder[0]
    assert bool(consumer and consumer.stream_deltas_enabled) == (platform == Platform.TELEGRAM)
    result = agent.run_conversation("Check notes.")
    assert client.chat.completions.create.call_count == len(responses)
    params = [frame["params"] for frame in frames if frame["params"]["type"] == "message.delta"]
    assert [p["seq"] for p in params] == sorted({p["seq"] for p in params})
    return result, [p["payload"] for p in params]


@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.WHATSAPP])
def test_im_tool_round_appends_after_committed_commentary(monkeypatch, platform):
    call = SimpleNamespace(index=0, id="call_1", function=SimpleNamespace(name="read_file", arguments='{"path":"notes"}'))
    result, deltas = _run_observed_conversation(monkeypatch, platform, [
        [chunk("Checking 🌙."), chunk(None, "tool_calls", [call])],
        [chunk("Done."), chunk(None, "stop")],
    ])
    assert any(m["role"] == "tool" and m["tool_call_id"] == "call_1" for m in result["messages"])
    assert result["final_response"] == "Done."
    assert [p["text"].strip() for p in deltas] == ["Checking 🌙.", "Done."]
    assert [(p["segment"], p["attempt"], p["offset"]) for p in deltas] == [(0, 1, 0), (0, 1, 12)]


@pytest.mark.parametrize("continuation", [" and second half.", "\nSecond half."])
def test_im_length_continuation_appends_after_accepted_fragment(monkeypatch, continuation):
    result, deltas = _run_observed_conversation(monkeypatch, Platform.WHATSAPP, [
        [chunk("First 🌙"), chunk(None, "length")],
        [chunk(continuation), chunk(None, "stop")],
    ])
    assert result["final_response"] == "First 🌙" + continuation
    assert "".join(p["text"] for p in deltas) == result["final_response"]
    assert [(p["segment"], p["attempt"], p["offset"]) for p in deltas] == [(0, 1, 0), (0, 1, 8)]
