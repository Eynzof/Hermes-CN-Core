"""[CN-fork] 辅助模型 auto 解析的 CN 专属行为（从 tests/agent/test_auxiliary_client.py 迁出的 fork 独有用例）。

P-039：auto 从不隐式探测 OpenRouter / Nous Portal；文本链只剩 local/custom -> api-key，
视觉 auto 只回退原生 Anthropic。官方 v0.23.6 的 _get_provider_chain() 仍是
openrouter -> nous -> local/custom -> api-key、_VISION_AUTO_PROVIDER_ORDER 仍是
("openrouter", "nous", "deepinfra")，需 agent 组在 agent/auxiliary_client.py 重新落地 P-039。

另含 fork 4e05c9f399（视觉绕开纯文本 provider：kimi-coding / minimax 系列）的用例。
"""
import logging
from unittest.mock import MagicMock, patch

import pytest

from agent.auxiliary_client import (
    _get_provider_chain,
    get_available_vision_backends,
    resolve_vision_provider_client,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Strip provider env vars so each test starts clean."""
    for key in (
        "OPENROUTER_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_KEY",
        "OPENAI_MODEL", "LLM_MODEL", "NOUS_INFERENCE_BASE_URL",
        "ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
        "NVIDIA_API_KEY", "NVIDIA_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    # Module-level unhealthy cache (10-min TTL) leaks between tests;
    # earlier tests that call _mark_provider_unhealthy() poison the
    # cache for later ones, causing _resolve_auto_route to skip providers
    # that the test patched to return valid clients.
    import agent.auxiliary_client as _aux_mod
    _aux_mod._aux_unhealthy_until.clear()
    _aux_mod._aux_unhealthy_logged_at.clear()
    yield
    _aux_mod._aux_unhealthy_until.clear()
    _aux_mod._aux_unhealthy_logged_at.clear()

class TestGetProviderChainP039:
    """_get_provider_chain() has no implicit OpenRouter / Nous rungs (P-039)."""

    def test_returns_local_and_direct_api_entries_only(self):
        chain = _get_provider_chain()
        assert len(chain) == 2
        labels = [label for label, _ in chain]
        assert labels == ["local/custom", "api-key"]
        # OpenRouter/Nous are deliberately not implicit fallback rungs. They
        # still work when selected as the main provider or an explicit aux task.
        assert "openrouter" not in labels
        assert "nous" not in labels
        # Codex is deliberately NOT in this chain — see _get_provider_chain
        # docstring. ChatGPT-account Codex has a shifting model allow-list;
        # guessing a model to fall back on breaks more often than it helps.
        assert "openai-codex" not in labels

class TestNousMissingAuth:

    def test_try_nous_missing_auth_does_not_mark_unhealthy(self, caplog):
        from agent.auxiliary_client import _is_provider_unhealthy, _try_nous

        with patch("agent.auxiliary_client._read_nous_auth", return_value=None), \
             patch("agent.auxiliary_client._resolve_nous_runtime_api", return_value=None), \
             patch("agent.auxiliary_client._select_pool_entry", return_value=(False, None)):
            with caplog.at_level(logging.WARNING, logger="agent.auxiliary_client"):
                client, model = _try_nous()

        assert client is None
        assert model is None
        assert any("no Nous authentication found" in record.message for record in caplog.records)
        assert not any("marking nous unhealthy" in record.message for record in caplog.records)
        assert _is_provider_unhealthy("nous") is False

class TestVisionAutoFallsBackToAnthropicOnly:
    """Vision auto skips text-only main providers and falls back to native Anthropic only (P-039)."""

    @pytest.mark.skip(reason="v0.23.6 gates kimi-coding vision per model via models.dev instead of skipping "
                             "the provider (Kimi Coding K2.5+ accepts images); the minimax cases below keep the CN skip")
    def test_kimi_coding_skipped_falls_through_to_anthropic(self, monkeypatch):
        """kimi-coding as main + vision auto → Anthropic (not Kimi or aggregators)."""
        fake_vision_client = MagicMock(name="anthropic_client")

        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_provider", lambda: "kimi-coding",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_model", lambda: "kimi-code",
        )
        # Guard: if the skip doesn't fire, _resolve_strict_vision_backend
        # and resolve_provider_client both would try kimi-coding — detect
        # either via the main-provider call and fail loud.
        rpc_mock = MagicMock(side_effect=AssertionError(
            "resolve_provider_client should NOT be called for kimi-coding "
            "on the vision auto path"))
        monkeypatch.setattr(
            "agent.auxiliary_client.resolve_provider_client", rpc_mock,
        )

        def fake_strict(provider, model=None):
            if provider == "anthropic":
                return fake_vision_client, "claude-haiku-4-5-20251001"
            raise AssertionError(
                f"strict vision backend should not be called for {provider!r} "
                "when main provider is kimi-coding"
            )
        monkeypatch.setattr(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            fake_strict,
        )

        provider, client, model = resolve_vision_provider_client()
        assert provider == "anthropic"
        assert client is fake_vision_client
        assert model == "claude-haiku-4-5-20251001"

    def test_minimax_cn_skipped_too(self, monkeypatch):
        """MiniMax M2.x is text-only on the current Anthropic-compatible endpoint."""
        fake_vision_client = MagicMock(name="anthropic_client")

        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_provider", lambda: "minimax-cn",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_model", lambda: "MiniMax-M2.7",
        )
        rpc_mock = MagicMock(side_effect=AssertionError(
            "resolve_provider_client should NOT be called for minimax-cn"))
        monkeypatch.setattr(
            "agent.auxiliary_client.resolve_provider_client",
            rpc_mock,
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            lambda p, m=None: (fake_vision_client, "claude-haiku")
            if p == "anthropic"
            else (None, None),
        )

        provider, client, _ = resolve_vision_provider_client()
        assert provider == "anthropic"
        assert client is fake_vision_client

    def test_minimax_cn_can_fall_through_to_anthropic(self, monkeypatch):
        """MiniMax auto mode can use the remaining dedicated Anthropic fallback."""
        fake_anthropic_client = MagicMock(name="anthropic_client")

        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_provider", lambda: "minimax-cn",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_model", lambda: "MiniMax-M2.7",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client.resolve_provider_client",
            MagicMock(side_effect=AssertionError(
                "resolve_provider_client should NOT be called for minimax-cn")),
        )

        def fake_strict(provider, model=None):
            if provider == "anthropic":
                return fake_anthropic_client, "claude-haiku-4-5-20251001"
            raise AssertionError(f"unexpected vision backend {provider!r}")

        monkeypatch.setattr(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            fake_strict,
        )

        provider, client, model = resolve_vision_provider_client()
        assert provider == "anthropic"
        assert client is fake_anthropic_client
        assert model == "claude-haiku-4-5-20251001"

    def test_available_backends_do_not_report_minimax(self, monkeypatch):
        """Setup/status should not advertise MiniMax as an available vision backend."""
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_provider", lambda: "minimax-cn",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_model", lambda: "MiniMax-M2.7",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client.resolve_provider_client",
            MagicMock(side_effect=AssertionError(
                "resolve_provider_client should NOT be called for minimax-cn")),
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            lambda p, m=None: (None, None),
        )

        assert get_available_vision_backends() == []

    def test_text_only_main_model_capability_skips_generic_provider(self, monkeypatch):
        """Known text-only models must not be used as auto vision backends."""
        fake_vision_client = MagicMock(name="anthropic_client")

        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_provider", lambda: "deepseek",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_model", lambda: "deepseek-chat",
        )
        monkeypatch.setattr(
        "agent.image_routing._lookup_supports_vision",
        lambda provider, model, config: False,
        )
        monkeypatch.setattr(
        "agent.auxiliary_client.resolve_provider_client",
        MagicMock(side_effect=AssertionError(
        "resolve_provider_client should NOT be called for a known text-only model")),
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            lambda p, m=None: (fake_vision_client, "claude-haiku")
            if p == "anthropic"
            else (None, None),
        )

        provider, client, model = resolve_vision_provider_client()
        assert provider == "anthropic"
        assert client is fake_vision_client
        assert model == "claude-haiku"

    def test_text_only_openrouter_main_model_uses_openrouter_vision_default(self, monkeypatch):
        """OpenRouter as main provider should fall back to its vision default model."""
        fake_or_client = MagicMock(name="openrouter_client")

        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_provider", lambda: "openrouter",
        )
        monkeypatch.setattr(
            "agent.auxiliary_client._read_main_model", lambda: "deepseek/deepseek-chat",
        )
        monkeypatch.setattr(
        "agent.image_routing._lookup_supports_vision",
        lambda provider, model, config: False,
        )
        monkeypatch.setattr(
        "agent.auxiliary_client.resolve_provider_client",
        MagicMock(side_effect=AssertionError(
        "resolve_provider_client should NOT be called for OpenRouter's text-only main model")),
        )

        def fake_strict(provider, model=None):
            assert provider == "openrouter"
            assert model is None
            return fake_or_client, "google/gemini-3-flash-preview"

        monkeypatch.setattr(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            fake_strict,
        )

        provider, client, model = resolve_vision_provider_client()
        assert provider == "openrouter"
        assert client is fake_or_client
        assert model == "google/gemini-3-flash-preview"


class TestVisionMainUnavailableP039:
    """From tests/agent/test_auxiliary_main_first.py (fork): main provider unavailable on the
    vision auto path -> only the native Anthropic strict backend is tried (P-039).

    v0.23.6 上已核对：主 provider 不可用时视觉 auto 只再试原生 Anthropic。
    """

    def test_main_unavailable_vision_falls_through_to_anthropic(self):
        """Main provider fails → fall back to the remaining strict vision backend."""
        fallback_client = MagicMock()

        def fake_strict(provider, model=None):
            assert provider == "anthropic"
            return fallback_client, "claude-haiku-4-5-20251001"

        with patch(
            "agent.auxiliary_client._read_main_provider", return_value="deepseek",
        ), patch(
            "agent.auxiliary_client._read_main_model", return_value="deepseek-chat",
        ), patch(
            "agent.auxiliary_client.resolve_provider_client",
            return_value=(None, None),
        ), patch(
            "agent.auxiliary_client._resolve_strict_vision_backend",
            side_effect=fake_strict,
        ), patch(
            "agent.auxiliary_client._resolve_task_provider_model",
            return_value=("auto", None, None, None, None),
        ):
            from agent.auxiliary_client import resolve_vision_provider_client

            provider, client, model = resolve_vision_provider_client()

        assert client is fallback_client
        assert provider == "anthropic"
        assert model == "claude-haiku-4-5-20251001"
