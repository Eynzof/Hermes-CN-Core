"""Behaviour-contract tests for length-continuation recovery into tool rounds (TLN-04, P-158).

When a streaming/length-truncated assistant text fragment is followed by a continuation
response that includes ``tool_calls``, ``agent/turn_tool_round.py`` must consume the
buffered ``truncated_response_parts`` and reset ``length_continue_retries`` on that tool
round:
1. ``message.interim`` for the tool round carries the full stitched text for that step;
2. Subsequent tool rounds and the final text response never inherit stale fragments;
3. Persisted history keeps strict role alternation, preserves the prompt-cache prefix,
   and does not duplicate the fragment prefix when reloaded for display;
4. Pure-text continuation (without tool rounds) keeps its existing behaviour unchanged.
"""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_constants import FINISH_REASON_LENGTH, PARTIAL_STREAM_STUB_ID
from tests.agent.test_run_agent import _mock_assistant_msg, _mock_response, _mock_tool_call


def _make_agent(*, session_db=None, session_id: str | None = None):
    from run_agent import AIAgent

    tool_defs = [
        {
            "type": "function",
            "function": {
                "name": "terminal",
                "description": "Run a shell command",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        }
    ]
    with (
        patch("tools.schemas.get_tool_definitions", return_value=tool_defs),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            session_id=session_id,
        )
        agent.client = MagicMock()
        agent._cached_system_prompt = "You are helpful."
        agent._use_prompt_caching = False
        agent.compression_enabled = False
        agent.save_trajectories = False
        agent._session_db = session_db
        agent.persistence = session_db
        return agent


def _stub_response(content: str, *, is_stub: bool = True):
    return SimpleNamespace(
        id=PARTIAL_STREAM_STUB_ID if is_stub else "chatcmpl-length",
        model="test/model",
        choices=[
            SimpleNamespace(
                index=0,
                message=_mock_assistant_msg(content=content),
                finish_reason=FINISH_REASON_LENGTH,
            )
        ],
        usage=None,
    )


def _tool_response(content: str | None, call_id: str, command: str = "echo ok"):
    tc = _mock_tool_call("terminal", {"command": command}, call_id=call_id)
    return _mock_response(content=content, tool_calls=[tc], finish_reason="tool_calls")


def _assert_valid_role_alternation(messages: list[dict]) -> None:
    """Assert strict role alternation and balanced tool calls/results."""
    for prev, cur in itertools.pairwise(messages):
        pr, cr = prev.get("role"), cur.get("role")
        assert not (pr == "user" and cr == "user"), f"Consecutive user rows: {prev!r} -> {cur!r}"
        assert not (pr == "assistant" and cr == "assistant"), (
            f"Consecutive assistant rows: {prev!r} -> {cur!r}"
        )
        if cr == "tool":
            assert pr in ("assistant", "tool"), f"Orphan tool row after {pr!r}"
    for idx, msg in enumerate(messages):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            expected_ids = [tc["id"] for tc in msg["tool_calls"]]
            actual_ids = []
            for follow in messages[idx + 1 :]:
                if follow.get("role") != "tool":
                    break
                actual_ids.append(follow.get("tool_call_id"))
            assert actual_ids == expected_ids, (
                f"Mismatched tool results at msg {idx}: expected {expected_ids}, got {actual_ids}"
            )


def _run_turn(agent, prompt: str, *, persist: bool = False):
    def _fake_tool(name, args, task_id=None, **kwargs):
        return json.dumps({"output": f"ran:{args.get('command', '')}", "exit_code": 0})

    patches = [
        patch("tools.calls.handle_function_call", side_effect=_fake_tool),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ]
    if not persist:
        patches.append(patch.object(agent, "_persist_session"))
    with patches[0], patches[1], patches[2]:
        if persist:
            return agent.run_conversation(prompt)
        with patches[3]:
            return agent.run_conversation(prompt)


class TestTruncatedContinuationIntoToolRound:
    """TLN-04: truncated text fragment followed by tool-calling continuation."""

    def test_stub_truncation_followed_by_tool_calls_seals_interim_and_does_not_leak_to_final(self):
        agent = _make_agent()
        interims: list[tuple[str, bool]] = []
        agent.interim_assistant_callback = lambda text, *, already_streamed=False: interims.append(
            (text, already_streamed)
        )

        seen_api_messages: list[list[dict]] = []
        orig_build = agent._build_api_kwargs

        def _spy_build(api_messages, tools_for_api=None):
            seen_api_messages.append([dict(m) for m in api_messages if isinstance(m, dict)])
            return orig_build(api_messages, tools_for_api=tools_for_api)

        agent.client.chat.completions.create.side_effect = [
            _tool_response("3.1 first step", "call_31", "echo 31"),
            _tool_response("3.2 second step", "call_32", "echo 32"),
            # Step 3.3 cut off mid-stream, then resumed with suffix + tool_calls.
            _stub_response("3.3 prefix before stream drop"),
            _tool_response("and suffix after recovery.", "call_33", "echo 33"),
            # Later tool rounds and plain-text final step.
            _tool_response("3.4 fourth step", "call_34", "echo 34"),
            _tool_response("3.5 fifth step", "call_35", "echo 35"),
            _mock_response(content="3.6 final summary", finish_reason="stop"),
        ]

        with patch.object(agent, "_build_api_kwargs", side_effect=_spy_build):
            result = _run_turn(agent, "run all steps")

        assert result["completed"] is True
        # 1. Step 3.3's interim carries both the truncated prefix and the recovered suffix.
        interim_texts = [text for text, _ in interims]
        assert len(interim_texts) == 5
        assert "3.1 first step" in interim_texts[0]
        assert "3.2 second step" in interim_texts[1]
        assert "3.3 prefix before stream drop" in interim_texts[2]
        assert "and suffix after recovery." in interim_texts[2]
        assert "3.4 fourth step" in interim_texts[3]
        assert "3.5 fifth step" in interim_texts[4]

        # 2. Final response must never inherit step 3.3's stale truncated prefix.
        assert result["final_response"] == "3.6 final summary"
        assert "3.3 prefix before stream drop" not in result["final_response"]

        # 3. Persisted messages: no leftover continuation marks, valid role alternation,
        # and no duplication of step 3.3's prefix onto the tool-calling row.
        msgs = result["messages"]
        _assert_valid_role_alternation(msgs)
        assert not any(
            m.get("_length_continuation_fragment") or m.get("_length_continuation_nudge")
            for m in msgs
            if isinstance(m, dict)
        )
        prefix_rows = [
            m for m in msgs if m.get("role") == "assistant" and "3.3 prefix before stream drop" in (m.get("content") or "")
        ]
        assert len(prefix_rows) == 1, f"Expected prefix in exactly one assistant row, got: {prefix_rows!r}"
        assert not prefix_rows[0].get("tool_calls")
        tool33_rows = [
            m
            for m in msgs
            if m.get("role") == "assistant"
            and any(tc.get("id") == "call_33" for tc in (m.get("tool_calls") or ()))
        ]
        assert len(tool33_rows) == 1
        assert tool33_rows[0]["content"] == "and suffix after recovery."

        # 4. Prompt-cache prefix parity: step 3.4's outgoing api_messages preserves the
        # exact prefix sent on step 3.3's continuation call (indices 0..len-1).
        # Calls: 0=3.1, 1=3.2, 2=3.3a(stub), 3=3.3b(cont+tool), 4=3.4(tool)
        cont_wire = seen_api_messages[3]
        step34_wire = seen_api_messages[4]
        assert step34_wire[: len(cont_wire)] == cont_wire

    def test_truncation_continuation_tool_only_with_empty_suffix_seals_prefix_and_resets_retry_budget(self):
        agent = _make_agent()
        interims: list[str] = []
        agent.interim_assistant_callback = lambda text, *, already_streamed=False: interims.append(text)

        agent.client.chat.completions.create.side_effect = [
            # Step 1: 2 truncations, then continuation emits tool call with empty text.
            _stub_response("Step 1 part A", is_stub=False),
            _stub_response("Step 1 part B", is_stub=False),
            _tool_response("", "call_1", "echo 1"),
            # Step 2: 3 truncations + final completion — only succeeds if step 1's tool
            # round reset length_continue_retries back to 0 (4-attempt ceiling).
            _stub_response("Step 2 part A"),
            _stub_response("Step 2 part B"),
            _stub_response("Step 2 part C"),
            _mock_response(content="Step 2 done.", finish_reason="stop"),
        ]

        result = _run_turn(agent, "two steps")

        assert result["completed"] is True
        assert len(interims) == 1
        assert "Step 1 part A" in interims[0]
        assert "Step 1 part B" in interims[0]
        assert "Step 2 part A" in result["final_response"]
        assert "Step 2 part C" in result["final_response"]
        assert "Step 2 done." in result["final_response"]
        assert "Step 1 part A" not in result["final_response"]
        assert "Step 1 part B" not in result["final_response"]
        _assert_valid_role_alternation(result["messages"])

    def test_pure_text_truncation_continuation_without_tools_unchanged(self):
        agent = _make_agent()
        agent.client.chat.completions.create.side_effect = [
            _stub_response("First half of plain reply"),
            _mock_response(content="Second half of plain reply", finish_reason="stop"),
        ]

        result = _run_turn(agent, "explain briefly")

        assert result["completed"] is True
        assert "First half of plain reply" in result["final_response"]
        assert "Second half of plain reply" in result["final_response"]
        _assert_valid_role_alternation(result["messages"])
        assert not any(
            m.get("_length_continuation_fragment") or m.get("_length_continuation_nudge")
            for m in result["messages"]
            if isinstance(m, dict)
        )

    def test_persisted_session_db_and_display_projection_have_no_duplication(self, tmp_path):
        from hermes_cli.web_routers.sessions import _project_for_display
        from persistence.conversation.messages import TranscriptRead, TranscriptView
        from persistence_assembly import open_persistence, profile_scope
        from tests.fixtures.storage_seed import seed_session
        from tui_gateway.server import _history_to_messages

        store = open_persistence(profile_scope(home=tmp_path))
        try:
            sid = "sess-tln04-history"
            seed_session(store, sid, "desktop")
            agent = _make_agent(session_db=store, session_id=sid)
            interims: list[str] = []
            agent.interim_assistant_callback = lambda text, *, already_streamed=False: interims.append(text)

            agent.client.chat.completions.create.side_effect = [
                _tool_response("3.1 step one", "call_31", "echo 31"),
                _stub_response("3.2 prefix before drop"),
                _tool_response("3.2 suffix after recovery", "call_32", "echo 32"),
                _tool_response("3.3 step three", "call_33", "echo 33"),
                _mock_response(content="3.4 final step", finish_reason="stop"),
            ]

            result = _run_turn(agent, "run persisted sequence", persist=True)
            assert result["completed"] is True

            # Live timeline order.
            assert [t.split()[0] for t in interims] == ["3.1", "3.2", "3.3"]
            assert "3.2 suffix after recovery" in interims[1]
            assert result["final_response"] == "3.4 final step"

            # Reload from SQLite and project through both REST (/api/sessions/{id}/messages)
            # and gateway (session.history) display pipelines.
            page = store.messages.read_transcript_page(
                sid, TranscriptRead(view=TranscriptView.ACTIVE, limit=100, latest=False)
            )
            stored_rows = [row.as_wire_row() for row in page.rows]
            rest_rows = _project_for_display(stored_rows)
            nudge_rows = [
                r
                for r in rest_rows
                if r.get("role") == "user" and "cut off by a network error" in (r.get("content") or "")
            ]
            assert len(nudge_rows) == 1
            assert nudge_rows[0].get("display_kind") == "hidden"

            visible_rest_assistants = [
                r for r in rest_rows if r.get("role") == "assistant" and r.get("display_kind") != "hidden"
            ]
            rest_texts = [r.get("content") or "" for r in visible_rest_assistants]
            assert rest_texts == [
                "3.1 step one",
                "3.2 prefix before drop",
                "3.2 suffix after recovery",
                "3.3 step three",
                "3.4 final step",
            ]

            history_msgs = _history_to_messages(stored_rows)
            history_users = [m for m in history_msgs if m.get("role") == "user"]
            assert [m["text"] for m in history_users] == ["run persisted sequence"]
            history_assistant_texts = [m["text"] for m in history_msgs if m.get("role") == "assistant"]
            assert history_assistant_texts == [
                "3.1 step one",
                "3.2 prefix before drop",
                "3.2 suffix after recovery",
                "3.3 step three",
                "3.4 final step",
            ]
        finally:
            store.close()


class TestRunToolRoundContinuationVerdict:
    """Direct contract on run_tool_round verdict fields and validation retries."""

    def test_bare_invalid_json_retry_preserves_fragments_while_appended_error_clears_them(self):
        from agent.turn_tool_round import run_tool_round

        agent = _make_agent()
        agent._invalid_json_retries = 0
        agent._invalid_tool_retries = 0

        # Case 1: invalid JSON (< 3 retries) does not append to messages — fragments must
        # stay intact for the immediate retry from the same nudge tail.
        messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "prefix", "_length_continuation_fragment": True},
            {"role": "user", "content": "[System: continue]", "_length_continuation_nudge": True},
        ]
        bad_json_tc = SimpleNamespace(
            id="call_bad_json",
            type="function",
            function=SimpleNamespace(name="terminal", arguments='{"command": "unterminated}'),
        )
        verdict = run_tool_round(
            agent,
            assistant_message=_mock_assistant_msg(content="suffix", tool_calls=[bad_json_tc]),
            finish_reason="tool_calls",
            messages=messages,
            conversation_history=[],
            api_call_count=2,
            effective_task_id="t",
            user_message="go",
            system_message="",
            active_system_prompt="",
            compression_attempts=0,
            max_compression_attempts=1,
            final_response=None,
            failed=False,
            _turn_exit_reason="unknown",
            truncated_tool_call_retries=0,
            current_turn_user_idx=0,
            truncated_response_parts=[("prefix", True)],
            length_continue_retries=1,
        )
        assert verdict.action == "continue"
        assert verdict.truncated_response_parts == [("prefix", True)]
        assert verdict.length_continue_retries == 1

        # Case 2: unknown tool name (< 3 retries) appends assistant+tool error rows — the
        # continuation nudge is answered, so fragments/retries must be cleared.
        unknown_tc = _mock_tool_call("nonexistent_tool", {}, call_id="call_unknown")
        verdict2 = run_tool_round(
            agent,
            assistant_message=_mock_assistant_msg(content="suffix", tool_calls=[unknown_tc]),
            finish_reason="tool_calls",
            messages=messages,
            conversation_history=[],
            api_call_count=3,
            effective_task_id="t",
            user_message="go",
            system_message="",
            active_system_prompt="",
            compression_attempts=0,
            max_compression_attempts=1,
            final_response=None,
            failed=False,
            _turn_exit_reason="unknown",
            truncated_tool_call_retries=0,
            current_turn_user_idx=0,
            truncated_response_parts=[("prefix", True)],
            length_continue_retries=1,
        )
        assert verdict2.action == "continue"
        assert verdict2.truncated_response_parts == []
        assert verdict2.length_continue_retries == 0
        assert not any(
            m.get("_length_continuation_fragment") or m.get("_length_continuation_nudge")
            for m in messages
        )
