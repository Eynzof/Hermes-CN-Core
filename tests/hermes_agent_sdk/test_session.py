"""Behavior contracts for ``hermes_agent_sdk.Session`` over a real AIAgent + fake provider."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_agent_sdk import SDKError, Session, SessionClosedError, TurnFailedError
from tests.fakes.fake_llm_provider import MODEL_ID, Error, FakeLLMServer, Text, ToolCall, write_hermes_home


def _fast(**options):
    """Session options that skip memory/context-file bootstrap (faster, hermetic)."""
    options.setdefault("skip_memory", True)
    options.setdefault("skip_context_files", True)
    return options


def test_session_defaults_follow_profile_config(sdk_home):
    with FakeLLMServer([Text("hello back")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            assert session.model == MODEL_ID
            assert session.provider == "custom"
            assert session.id and session.session_id == session.id
            assert session.closed is False
            assert session.history == []
            assert session.last_result is None
            assert session.prompt("hello") == "hello back"
            assert len(session.history) == 2
            assert session.usage()["requests"] == 1


def test_default_toolsets_follow_the_cli_platform_config(sdk_home):
    with FakeLLMServer([Text("ok")], main_predicate=lambda _body: True) as srv:
        write_hermes_home(sdk_home, srv.base_url, extra_config="platform_toolsets:\n  cli:\n    - file\n")
        with Session(**_fast()) as session:
            assert session.prompt("hi") == "ok"
            names = [tool["function"]["name"] for tool in srv.main_requests()[-1].get("tools", [])]
            assert "read_file" in names
            assert "terminal" not in names


def test_prompt_reuses_conversation_history_across_turns(sdk_home):
    with FakeLLMServer([Text("first"), Text("second")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            assert session.prompt("one") == "first"
            assert session.prompt("two") == "second"
            reqs = srv.main_requests()
            assert len(reqs) == 2
            second = reqs[1]["messages"]
            user_texts = [m.get("content") for m in second if m.get("role") == "user"]
            assistant_texts = [m.get("content") for m in second if m.get("role") == "assistant"]
            assert user_texts == ["one", "two"]
            assert assistant_texts == ["first"]
            # history is exposed as a copy: mutating it cannot corrupt the session
            snapshot = session.history
            snapshot.append({"role": "user", "content": "injected"})
            assert len(session.history) == 4
            assert session.last_result["final_response"] == "second"


def test_stream_callback_receives_text_deltas(sdk_home):
    with FakeLLMServer([Text("stream me please", chunk_chars=4)]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        chunks: list[str] = []
        with Session(**_fast()) as session:
            answer = session.prompt("go", stream_callback=chunks.append)
            assert answer == "stream me please"
            assert "".join(chunks) == answer


def test_clear_drops_history_and_rotates_session_id(sdk_home):
    with FakeLLMServer([Text("old-answer"), Text("new-answer")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            session.prompt("old question")
            old_id = session.id
            session.clear()
            assert session.history == []
            assert session.last_result is None
            assert session.id != old_id
            assert session.prompt("new question") == "new-answer"
            last = srv.main_requests()[-1]["messages"]
            user_texts = [m.get("content") for m in last if m.get("role") == "user"]
            assert user_texts == ["new question"]


def test_empty_toolsets_exposes_no_tools(sdk_home):
    # A tool-less request looks like an aux call to the fake provider; force it onto the main script.
    with FakeLLMServer([Text("plain answer")], main_predicate=lambda _body: True) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast(enabled_toolsets=[])) as session:
            assert session.prompt("hi") == "plain answer"
            assert session.agent.tools == []
            assert not srv.main_requests()[-1].get("tools")


def test_prompt_rejects_empty_and_non_string_text():
    with Session(**_fast()) as session:
        with pytest.raises(ValueError):
            session.prompt("   ")
        with pytest.raises(TypeError):
            session.prompt(123)  # type: ignore[arg-type]


def test_prompt_raises_turn_failed_error_and_run_returns_the_failed_result(sdk_home):
    with FakeLLMServer([Error(400, "scripted bad request"), Error(400, "scripted bad request")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            with pytest.raises(TurnFailedError) as excinfo:
                session.prompt("hello")
            assert excinfo.value.result.get("failed") is True
            assert "scripted bad request" in str(excinfo.value)
            assert session.last_result is excinfo.value.result
            raw = session.run("again")
            assert raw.get("failed") is True


def test_cancel_between_turns_is_a_no_op_and_does_not_poison_the_next_turn(sdk_home):
    with FakeLLMServer([Text("first"), Text("second")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            assert session.cancel() is False  # no agent built yet
            assert session.prompt("one") == "first"
            assert session.cancel() is False  # between turns: nothing to interrupt
            assert session.prompt("two") == "second"


def test_cancel_interrupts_a_running_turn(sdk_home):
    slow = "slow " * 80
    with FakeLLMServer(
        [Text(slow, chunk_chars=2, delay_per_chunk=0.02), Text("after cancel")]
    ) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            started = threading.Event()
            outcome: dict[str, object] = {}

            def on_chunk(chunk: str) -> None:
                if chunk.strip():
                    started.set()

            def worker() -> None:
                try:
                    outcome["result"] = session.run("slow turn", stream_callback=on_chunk)
                except BaseException as exc:  # surfaced to the assertion below
                    outcome["error"] = exc

            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            try:
                assert started.wait(timeout=10), "stream callback never fired"
                assert session.cancel() is True
            finally:
                thread.join(timeout=30)
            assert not thread.is_alive()
            assert "error" not in outcome, outcome.get("error")
            result = outcome["result"]
            assert isinstance(result, dict)
            assert result.get("interrupted") is True
            assert session.prompt("next") == "after cancel"


def test_closed_session_rejects_operations():
    session = Session(**_fast())
    session.close()
    session.close()  # idempotent
    assert session.closed is True
    with pytest.raises(SessionClosedError):
        session.prompt("hi")
    with pytest.raises(SessionClosedError):
        session.clear()
    with pytest.raises(SessionClosedError):
        session.compact()
    with pytest.raises(SessionClosedError):
        _ = session.agent
    assert session.cancel() is False


def test_compact_returns_none_without_enough_history(sdk_home):
    with FakeLLMServer([Text("hi")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            assert session.compact() is None  # no agent yet
            session.prompt("one")
            assert session.compact() is None  # 2 messages < MIN_MESSAGES


def _summary_response(text: str) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = text
    return response


def test_compact_previews_then_summarizes_history_in_place(sdk_home):
    turns = 12
    script = [Text(f"answer-{i} " + "x" * 400) for i in range(turns)] + [Text("after-compact")]
    with FakeLLMServer(script) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            for i in range(turns):
                session.prompt(f"question-{i} " + "y" * 400)
            before = len(session.history)
            sid = session.id
            preview = session.compact(preview=True)
            assert preview is not None and preview.status == "preview"
            assert len(session.history) == before
            response = _summary_response("## Goal\nnumber questions\n## Progress\neleven answered")
            with patch("agent.context_compressor.call_llm", lambda **_kw: response):
                result = session.compact()
            assert result is not None and result.status == "compressed"
            assert len(session.history) < before
            assert session.id == sid  # in-place compression keeps the session id
            assert session.usage()["messages"] == len(session.history)
            compacted_len = len(session.history)
            assert session.prompt("after-compact question") == "after-compact"
            sent = srv.main_requests()[-1]["messages"]
            convo = [m for m in sent if m.get("role") != "system"]
            # the request carries the compressed transcript, not the original 24 messages
            assert len(convo) == compacted_len + 1
            contents = [str(m.get("content") or "") for m in convo]
            # middle exchanges are no longer full messages (the summary quotes a snippet only)
            assert not any(content.startswith("question-5 ") for content in contents)
            assert contents[-1] == "after-compact question"
            # partial compaction (keep_last) leaves the tail verbatim
            tail_before = [str(m.get("content") or "") for m in session.history[-4:]]
            with patch("agent.context_compressor.call_llm", lambda **_kw: response):
                partial = session.compact(keep_last=2)
            assert partial is not None and partial.status == "compressed"
            assert [str(m.get("content") or "") for m in session.history[-4:]] == tail_before
            with pytest.raises(ValueError):
                session.compact(keep_last=0)


def test_compact_rotation_reanchors_session_id_and_session_state(sdk_home):
    from tools import approval

    with FakeLLMServer([Text("a1"), Text("a2")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast(persist=True)) as session:
            session.prompt("one")
            session.prompt("two")
            old_id = session.id
            rotated = "rotated-session-id-for-test"
            approval.enable_session_yolo(old_id)
            try:
                def fake_compress(agent, history, request, *, task_id):
                    assert task_id == old_id
                    agent.session_id = rotated
                    return SimpleNamespace(status="compressed", after_messages=history[:2])

                with patch("agent.conversation_compression_manual.compress_now", fake_compress), patch.object(
                    session.agent, "_flush_messages_to_session_db"
                ) as flush:
                    result = session.compact()
                assert result.status == "compressed"
                assert session.id == rotated
                assert len(session.history) == 2
                assert approval.is_session_yolo_enabled(rotated) is True
                assert approval.is_session_yolo_enabled(old_id) is False
                flush.assert_called_once()
                assert len(flush.call_args.args[0]) == 2
                assert flush.call_args.args[1] is None
            finally:
                approval.clear_session(old_id)
                approval.clear_session(rotated)


def test_persist_and_resume_restore_the_transcript(sdk_home):
    with FakeLLMServer([Text("p1"), Text("p2")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        first = Session(**_fast(persist=True))
        sid = first.id
        try:
            assert first.prompt("remember alpha") == "p1"
        finally:
            first.close()
        resumed = Session.resume(sid, **_fast())
        try:
            assert resumed.id == sid
            assert [m.get("role") for m in resumed.history] == ["user", "assistant"]
            assert "remember alpha" in str(resumed.history[0].get("content"))
            assert resumed.prompt("what did I say?") == "p2"
            user_texts = [
                m.get("content") for m in srv.main_requests()[-1]["messages"] if m.get("role") == "user"
            ]
            assert user_texts == ["remember alpha", "what did I say?"]
        finally:
            resumed.close()
        with Session.resume(f"  {sid}  ", **_fast()) as again:
            assert again.id == sid
            assert again.history and again.history[0].get("role") == "user"
        with pytest.raises(SDKError):
            Session.resume("missing-session-id", **_fast())


def test_in_memory_session_is_not_resumable(sdk_home):
    with FakeLLMServer([Text("ephemeral")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(**_fast()) as session:
            assert session.prompt("hi") == "ephemeral"
            sid = session.id
        with pytest.raises(SDKError):
            Session.resume(sid, **_fast())


def test_async_wrappers_run_turns(sdk_home):
    with FakeLLMServer([Text("async-1"), Text("async-2"), Text("async-3")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        from hermes_agent_sdk import prompt_async

        assert asyncio.run(prompt_async("a")) == "async-1"
        with Session(**_fast()) as session:
            assert asyncio.run(session.aprompt("b")) == "async-2"
        assert asyncio.run(prompt_async("c")) == "async-3"
