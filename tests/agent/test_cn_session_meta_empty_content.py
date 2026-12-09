"""[CN-fork] P-024：sanitize_api_messages 丢弃空内容的 assistant/user 消息。

从 fork 的 tests/run_agent/test_session_meta_filtering.py 迁来（官方 v0.23.6 把该文件搬到
tests/agent/test_session_meta_filtering.py 且不含本类）。``AIAgent._sanitize_api_messages``
在 run_agent 中仍转发到 ``agent.agent_runtime_helpers.sanitize_api_messages``。
"""

from run_agent import AIAgent


class TestSanitizeApiMessagesEmptyContentFilter:

    def test_drops_assistant_with_empty_string_content(self):
        """Regression test for MiMo HTTP 400: 'text is not set'."""
        msgs = [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "long conversation..."},
            {"role": "assistant", "content": ""},  # <-- compressed to empty
            {"role": "user", "content": "continue"},
        ]
        out = AIAgent._sanitize_api_messages(msgs)
        assert len(out) == 3
        assert all(
            not (m.get("role") in {"assistant", "user"}
                 and not m.get("tool_calls")
                 and m.get("content") == "")
            for m in out
        )

    def test_drops_user_with_empty_string_content(self):
        msgs = [
            {"role": "user", "content": ""},
            {"role": "assistant", "content": "hello"},
        ]
        out = AIAgent._sanitize_api_messages(msgs)
        assert len(out) == 1
        assert out[0]["role"] == "assistant"

    def test_preserves_tool_with_empty_content(self):
        """Tool messages are handled by orphan repair, not empty-content filter."""
        msgs = [
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": ""},
        ]
        out = AIAgent._sanitize_api_messages(msgs)
        # The tool message is preserved (it has a matching call_id, content="" is valid tool result)
        assert len(out) == 2

    def test_empty_content_with_tool_calls_is_preserved(self):
        """Critical: assistant with content=\"\" but tool_calls MUST survive."""
        msgs = [
            {"role": "user", "content": "do X"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c99", "function": {"name": "run_cmd", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c99", "content": "done"},
        ]
        out = AIAgent._sanitize_api_messages(msgs)
        assert len(out) == 3
        assert out[1]["tool_calls"] is not None

    def test_no_false_positive_on_none_content(self):
        """Messages where 'content' key is absent (None) should not be dropped."""
        msgs = [
            {"role": "user", "content": "hello"},
            {"role": "assistant"},  # no content key at all
        ]
        out = AIAgent._sanitize_api_messages(msgs)
        assert len(out) == 2  # preserved — let the API reject if needed

    def test_preserves_assistant_with_codex_reasoning_items(self):
        """Codex reasoning replay relies on empty-content assistant messages."""
        msgs = [
            {"role": "user", "content": "continue"},
            {"role": "assistant", "content": "", "finish_reason": "incomplete",
             "codex_reasoning_items": [{"type": "reasoning", "id": "rs_001"}]},
        ]
        out = AIAgent._sanitize_api_messages(msgs)
        assert len(out) == 2
        assert out[1].get("codex_reasoning_items")
