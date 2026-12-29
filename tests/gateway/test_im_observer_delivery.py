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


def _observed_turn():
    events = SessionEvents()
    events.turn_segments = (1, TurnSegments())
    live = SimpleNamespace(event_stream=events)
    turn = _turn(Platform.WHATSAPP, [], live=live)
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
    assert frames[-1]["params"]["payload"]["text"] == "seen"


def test_observed_im_stream_drop_retries_full_request_without_sending_stub(monkeypatch):
    from run_agent import AIAgent
    from tui_gateway.contracts import registry

    def chunk(text, finish=None):
        delta = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None, reasoning=None)
        return SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish)],
                               model=None, usage=None)

    def interrupted():
        yield chunk("\n半🌙")
        yield chunk("\n")
        yield chunk("截")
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
    assert [(p["attempt"], p["offset"], p["text"]) for p in payloads] == [
        (1, 0, "半🌙"), (1, 3, "\n"), (1, 4, "截"), (2, 0, "完整"), (2, 2, "\n答复"),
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
