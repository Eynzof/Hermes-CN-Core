"""[CN-fork] P-242. The serialized SDK request, including late extra_body and SSE."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from run_agent import AIAgent

SCREENSHOT = ("DeepSeek V4.1 reasoning_effort must be low, high, xhigh, max, "
              "or an integer within [1, 100] in chat_template_kwargs")
UNKNOWN = "Unknown parameter: 'reasoning_effort'"


@pytest.fixture
def relay():
    requests, failures = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            if not self.path.endswith(("/chat/completions", "/responses")):
                self.send_error(404)
                return
            requests.append(body)
            if failures and body["model"] != "other-seat":
                err = failures.pop(0)
                if callable(err):
                    err = err()
                if isinstance(err, tuple):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    delta, reason = err
                    chunk = {"id": "chatcmpl-stream", "model": body["model"], "created": 10,
                             "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta}]}
                    failure = {"error": {"code": 400, "message": reason, "param": "reasoning_effort"}}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(failure)}\n\n".encode())
                    return
                self.send_response(400)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": err if isinstance(err, dict) else {
                    "message": err, "type": "invalid_request_error"}}).encode())
                return
            stream = body.get("stream", False)
            self.send_response(200)
            self.send_header("content-type", "text/event-stream" if stream else "application/json")
            self.end_headers()
            if self.path.endswith("/responses"):
                message = {"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": "pong", "annotations": []}]}
                response = {"id": "resp_test", "object": "response", "status": "completed",
                            "model": body["model"], "output": [message],
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
                if stream:
                    events = [{"type": "response.created", "response": response},
                              {"type": "response.output_item.done", "output_index": 0, "item": message},
                              {"type": "response.completed", "response": response}]
                    for event in events:
                        self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                else:
                    self.wfile.write(json.dumps(response).encode())
                return
            choice = {"index": 0, "finish_reason": "stop",
                      "delta" if stream else "message": {"role": "assistant", "content": "pong"}}
            result = json.dumps({"id": "chatcmpl-test", "model": body["model"], "created": 10,
                                 "object": "chat.completion.chunk" if stream else "chat.completion",
                                 "choices": [choice]})
            self.wfile.write((f"data: {result}\n\ndata: [DONE]\n\n" if stream else result).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests, failures
        finally:
            server.shutdown()
            thread.join(timeout=5)


def make_agent(url, effort=None, *, stream=False, model="unknown-relay"):
    from hermes_constants import parse_reasoning_effort
    agent = AIAgent(api_key="test-key", base_url=url, model=model, provider="custom",
                    quiet_mode=True, skip_context_files=True, skip_memory=True,
                    save_trajectories=False, enabled_toolsets=[], max_iterations=2,
                    reasoning_config=parse_reasoning_effort(effort))
    agent._disable_streaming = not stream
    return agent


def ask(agent):
    return agent.run_conversation("ping", conversation_history=[], task_id="test")


@pytest.mark.parametrize("stream", [True, False])
def test_two_default_turns_omit_controls(relay, stream):
    url, requests, _ = relay
    agent = make_agent(url, stream=stream)
    for _ in range(2):
        assert ask(agent)["final_response"] == "pong"
    assert len(requests) == 2
    for body in requests:
        assert bool(body.get("stream")) == stream
        assert not {"reasoning", "reasoning_effort", "chat_template_kwargs"} & body.keys()


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("param", [None, "reasoning_effort"])
def test_rejection_cache_hit_and_eviction(relay, stream, param, monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    url, requests, errors = relay
    agent = make_agent(url, "medium", stream=stream)
    notices = []
    agent.status_callback = lambda kind, msg: notices.append((kind, msg))
    errors.append({"message": SCREENSHOT, "param": param})
    for _ in range(2):
        assert ask(agent)["final_response"] == "pong"
    assert [r.get("reasoning_effort") for r in requests] == ["medium", "high", "high"]
    assert [msg for k, msg in notices if k == "reasoning_adjusted"] == ["当前模型不支持「中」，已自动改用「高」。"]
    errors.append(UNKNOWN)
    for _ in range(2):
        assert ask(agent)["final_response"] == "pong"
    assert [r.get("reasoning_effort") for r in requests[3:]] == ["high", None, None]
    assert agent.reasoning_config["effort"] == "medium"
    assert [msg for k, msg in notices if k == "reasoning_adjusted"][1:] == ["当前模型不支持指定思考深度，已使用模型默认设置。"]


def test_late_override_not_reinjected(relay):
    url, requests, errors = relay
    agent = make_agent(url, "high")
    override = {"reasoning_effort": "medium", "sampling": {"a": 1},
                "chat_template_kwargs": {"reasoning_effort": "medium", "keep": True}}
    agent.request_overrides = {"extra_body": override, "prompt_cache_key": "stable"}
    errors.extend(["reasoning_effort must be one of: low, high", UNKNOWN])
    assert ask(agent)["final_response"] == "pong"
    assert [r.get("reasoning_effort") for r in requests] == ["medium", "low", None]
    assert [r["chat_template_kwargs"].get("reasoning_effort") for r in requests] == ["medium", "low", None]
    for body in requests:
        assert body["chat_template_kwargs"]["keep"] and body["sampling"] == {"a": 1}
        for key in ("messages", "tools", "prompt_cache_key"):
            assert body.get(key) == requests[0].get(key)
    assert override["chat_template_kwargs"]["reasoning_effort"] == override["reasoning_effort"] == "medium"


@pytest.mark.parametrize("error", [
    "tools[0].function.parameters.properties.reasoning_effort is not supported",
    "chat_template_kwargs: Extra inputs are not permitted",
    "reasoning_effort must be 'none' when enable_thinking is false",
    {"message": SCREENSHOT, "param": "messages[0].reasoning_content"},
])
def test_unrelated_rejections_are_not_replayed(relay, error):
    url, requests, errors = relay
    errors.append(error)
    assert ask(make_agent(url, "medium"))["failed"]
    assert len(requests) == 1


def test_exhaustion_stays_bounded_without_negative_cache(relay):
    url, requests, errors = relay
    agent = make_agent(url, "max")
    errors.extend(["reasoning_effort must be one of low, high"] * 3)
    result = ask(agent)
    assert result["failed"] and "/new" not in result["final_response"]
    assert [r.get("reasoning_effort") for r in requests] == ["max", "high", None]
    assert ask(agent)["final_response"] == "pong"
    assert requests[-1]["reasoning_effort"] == "max"


def test_no_control_no_replay(relay):
    url, requests, errors = relay
    errors.append(SCREENSHOT)
    assert ask(make_agent(url))["failed"]
    assert len(requests) == 1


def test_responses_sdk_omits_unset_and_keeps_encrypted_replay_on_repair(relay):
    from openai import OpenAI
    from agent.reasoning.cache import route
    from agent.reasoning.recovery import Recovery
    from agent.reasoning.rejections import Rejection
    from agent.transports.codex import ResponsesApiTransport

    url, requests, _ = relay
    args = dict(model="deepseek-v4-1-flash", provider="custom", base_url=url,
                messages=[{"role": "user", "content": "ping"}], session_id="s",
                replay_encrypted_reasoning=True)
    transport = ResponsesApiTransport()
    with OpenAI(api_key="test-key", base_url=url) as client:
        for _ in range(2):
            client.responses.create(**transport.build_kwargs(**args))
        body = transport.build_kwargs(**args, reasoning_config={"effort": "medium"})
        state = Recovery.start(route("custom", url, "codex_responses", args["model"]), "medium", body)
        client.responses.create(**state.prepare(body))
        assert state.reject(Rejection("reasoning.effort"))
        client.responses.create(**state.prepare(body))
    assert len(requests) == 4
    for r in [*requests[:2], requests[-1]]:
        assert not {"reasoning", "reasoning_effort", "chat_template_kwargs"} & r.keys()
    assert requests[2]["reasoning"]["effort"] == "high"
    for key in ("include", "input", "prompt_cache_key"):
        assert requests[2][key] == requests[3][key]


def aux_args(url):
    return dict(provider="custom", api_key="test-key", base_url=url, model="aux-model",
                messages=[{"role": "user", "content": "title"}], reasoning_config={"enabled": True, "effort": "medium"})


@pytest.mark.parametrize("async_mode, task", [(False, "title_generation"), (True, "compression")])
def test_auxiliary_sees_the_same_allowed_list(relay, async_mode, task):
    from agent.auxiliary_client import async_call_llm, call_llm

    url, requests, errors = relay
    errors.append(SCREENSHOT)
    args = aux_args(url)
    if async_mode:
        async def two():
            return [await async_call_llm(task=task, **args) for _ in range(2)]
        answers = asyncio.run(two())
    else:
        answers = [call_llm(task=task, **args) for _ in range(2)]
    assert [r.choices[0].message.content for r in answers] == ["pong", "pong"]
    assert [r.get("reasoning_effort") for r in requests] == ["medium", "high", "high"]


def test_moa_retries_just_the_rejected_reference(relay, monkeypatch):
    from agent import moa_loop

    url, requests, errors = relay
    errors.append(SCREENSHOT)
    monkeypatch.setattr(moa_loop, "_slot_runtime", lambda slot: dict(
        provider="custom", model=slot["model"], base_url=url, api_key="test-key"))
    slots = [{"provider": "custom", "model": model, "reasoning_effort": "medium"}
             for model in ("advisor", "other-seat")]
    answers = moa_loop._run_references_parallel(slots, [{"role": "user", "content": "ping"}], reference_timeout=60)
    assert [a[1] for a in answers] == ["pong", "pong"]
    assert [r["reasoning_effort"] for r in requests if r["model"] == "advisor"] == ["medium", "high"]
    assert [r["reasoning_effort"] for r in requests if r["model"] == "other-seat"] == ["medium"]


def test_moa_streaming_aggregator_learns_only_after_drain(relay):
    from agent.auxiliary_client import call_llm

    url, requests, errors = relay
    errors.append(SCREENSHOT)
    for _ in range(2):
        chunks = list(call_llm(task="moa_aggregator", stream=True, **aux_args(url)))
        assert chunks[0].choices[0].delta.content == "pong"
    assert [r["reasoning_effort"] for r in requests] == ["medium", "high", "high"]
    assert all(r["stream"] for r in requests)


def test_parent_repair_does_not_change_child_route(relay):
    from agent.subagents.config import _child_reasoning, ResolvedReasoning

    url, requests, errors = relay
    parent = make_agent(url, "medium")
    errors.append(SCREENSHOT)
    assert ask(parent)["final_response"] == "pong"
    child = make_agent(url + "/child")
    child.is_subagent = True
    child.reasoning_config = _child_reasoning(parent, {}, None)
    assert child.reasoning_config is not parent.reasoning_config
    assert _child_reasoning(parent, {}, ResolvedReasoning(None)) is None
    assert ask(child)["final_response"] == "pong"
    assert [r.get("reasoning_effort") for r in requests] == ["medium", "high", "medium"]


@pytest.mark.parametrize("delta", [
    {"content": "partial"}, {"reasoning_content": "partial"},
    {"tool_calls": [{"id": "call", "type": "function", "index": 0, "function": {"name": "test", "arguments": "{"}}]},
])
def test_sse_does_not_reopen_after_delivery(relay, delta):
    url, requests, errors = relay
    agent = make_agent(url, "medium", stream=True)
    errors.append((delta, SCREENSHOT))
    ask(agent)
    assert [r.get("reasoning_effort") for r in requests] == ["medium"]


def test_cancellation_before_repair(relay):
    url, requests, errors = relay
    agent = make_agent(url, "medium")

    def cancel():
        agent.interrupt()
        return SCREENSHOT

    errors.append(cancel)
    ask(agent)
    assert len(requests) == 1


def test_none_requires_a_positive_mandate(relay, monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    url, requests, errors = relay
    agent = make_agent(url, "none")
    notices = []
    agent.status_callback = lambda kind, msg: notices.append((kind, msg))
    errors.append(SCREENSHOT)
    for _ in range(2):
        assert ask(agent)["final_response"] == "pong"
    assert [r["reasoning_effort"] for r in requests] == ["none", "low", "low"]
    assert [msg for k, msg in notices if k == "reasoning_adjusted"] == ["当前模型无法关闭思考，已使用最低档。"]
    assert agent.reasoning_config["enabled"] is False


@pytest.mark.parametrize("async_mode", [True, False])
def test_fallback_candidate_repair_is_destination_local(relay, async_mode):
    from openai import OpenAI, AsyncOpenAI
    from agent.auxiliary_fallback_recovery import send_with_parameter_rungs, send_with_parameter_rungs_async

    url, requests, errors = relay
    errors.append(SCREENSHOT)
    kwargs = {"model": "candidate", "reasoning_effort": "medium", "messages": [{"role": "user", "content": "ping"}]}

    def send(client, body):
        return client.chat.completions.create(**body)

    if async_mode:
        async def two():
            async with AsyncOpenAI(api_key="test-key", base_url=url) as client:
                return [await send_with_parameter_rungs_async(send, client, kwargs, task="compression",
                                                            provider="custom", base_url=url) for _ in range(2)]
        answers = asyncio.run(two())
    else:
        with OpenAI(api_key="test-key", base_url=url) as client:
            answers = [send_with_parameter_rungs(send, client, kwargs, task="title_generation",
                                                 provider="custom", base_url=url) for _ in range(2)]
    assert [r.choices[0].message.content for r, _, _ in answers] == ["pong", "pong"]
    assert [r["reasoning_effort"] for r in requests] == ["medium", "high", "high"]
    assert kwargs["reasoning_effort"] == "medium"


@pytest.mark.parametrize("provider, model, param, preserved", [
    ("openrouter", "anthropic/claude-opus-5.5", "verbosity", ()),
    ("nous", "qwen/qwen3", "reasoning", ("tags",)),
    ("minimax", "MiniMax-M3", "thinking", ("reasoning_split",)),
    ("zai", "glm-5.3", "reasoning_effort", ()),
    ("kimi-coding", "kimi-k3", "reasoning_effort", ()),
    ("deepseek", "deepseek-v4-pro", "reasoning_effort", ("thinking",)),
])
def test_real_profile_controls_stay_omitted_on_sdk_retry(relay, provider, model, param, preserved):
    from openai import OpenAI
    from agent.auxiliary_fallback_recovery import send_with_parameter_rungs
    from agent.transports.chat_completions import ChatCompletionsTransport
    from providers import get_provider_profile

    url, requests, errors = relay
    errors.append({"param": param, "message": "Unknown parameter"})
    args = ChatCompletionsTransport().build_kwargs(
        model, [{"role": "user", "content": "ping"}], provider_profile=get_provider_profile(provider),
        base_url="https://api.minimax.io/v1" if provider == "minimax" else url,
        supports_reasoning=True, reasoning_config={"enabled": True, "effort": "high"})
    with OpenAI(api_key="test-key", base_url=url) as client:
        response, failure, _ = send_with_parameter_rungs(lambda c, kw: c.chat.completions.create(**kw),
                                                        client, args, task="compression", provider=provider, base_url=url)
    assert failure is None and response.choices[0].message.content == "pong"
    assert len(requests) == 2
    first, last = requests
    assert param in first and param not in last
    for name in ("messages", *preserved):
        assert last[name] == first[name]
    if provider == "deepseek":
        assert last["thinking"] == {"type": "enabled"}
    if provider == "kimi-coding":
        assert "thinking" not in first and "thinking" not in last


def test_aux_responses_uses_actual_vocabulary_and_keeps_encrypted_include(relay):
    from openai import OpenAI
    from agent.auxiliary_client import CodexAuxiliaryClient
    from agent.auxiliary_fallback_recovery import send_with_parameter_rungs

    url, requests, errors = relay
    model = "deepseek-v4.1-flash"
    kwargs = {"model": model, "messages": [{"role": "user", "content": "ping"}], "reasoning_effort": "medium"}
    errors.append({"param": "reasoning.effort", "message": "Unknown parameter"})
    with OpenAI(api_key="test-key", base_url=url) as client:
        shim = CodexAuxiliaryClient(client, model)
        response, failure, _ = send_with_parameter_rungs(lambda c, kw: c.chat.completions.create(**kw),
                                                        shim, kwargs, task="compression", provider="custom", base_url=url)
    assert failure is None and response.choices[0].message.content == "pong"
    assert len(requests) == 2
    first, last = requests
    assert first["reasoning"]["effort"] == "high" and "reasoning" not in last
    assert first["include"] == last["include"] == ["reasoning.encrypted_content"]
    assert first["input"] == last["input"]
