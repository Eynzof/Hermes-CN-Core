"""[CN-fork] P-018：SDK 客户端构造前的空 API key 守卫。

从 fork 的 tests/run_agent/test_init_fallback_on_exhausted_pool.py 迁来（官方 v0.23.6
把该文件搬到 tests/agent/ 并删除了 tests/run_agent/）。补丁目标按官方新布局改写：
``tools.schemas.get_tool_definitions`` / ``tools.schemas.check_toolset_requirements`` /
``agent.process_bootstrap.OpenAI``。
"""
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent


def _make_tool_defs():
    return [{"type": "function", "function": {"name": "web_search",
             "description": "search", "parameters": {"type": "object", "properties": {}}}}]


def test_init_raises_graceful_error_when_api_key_empty_chat_completions():
    """resolve_provider_client 返回 api_key 为空的客户端时，chat_completions 守卫必须在
    构造 OpenAI SDK 之前抛出统一的 RuntimeError。"""
    def fake_resolve(*args, **kwargs):
        c = MagicMock()
        c.api_key = ""
        c.base_url = "https://openrouter.ai/api/v1"
        c._custom_headers = None
        return c, "gpt-4o"

    with patch("agent.auxiliary_client.resolve_provider_client", side_effect=fake_resolve), \
         patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs()), \
         patch("tools.schemas.check_toolset_requirements", return_value={}), \
         patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()):

        with pytest.raises(RuntimeError, match=r"no API key \(param empty, env vars unset\)"):
            AIAgent(
                provider="openrouter",
                model="gpt-4o",
                api_key="",
                base_url=None,
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )


def test_init_raises_graceful_error_when_api_key_empty_anthropic():
    """anthropic provider 显式传空 api_key 时，anthropic_messages 守卫必须在调用
    build_anthropic_client 之前抛出统一的 RuntimeError。"""
    with patch("agent.anthropic_adapter.resolve_anthropic_token", return_value=None, create=True), \
         patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs()), \
         patch("tools.schemas.check_toolset_requirements", return_value={}), \
         patch("agent.anthropic_adapter.build_anthropic_client", return_value=MagicMock()):

        with pytest.raises(RuntimeError, match=r"no API key \(param empty, env vars unset\)"):
            AIAgent(
                provider="anthropic",
                model="claude-opus-4",
                api_key="",
                base_url="https://api.anthropic.com",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )
