"""Relay providers fall back to the vendor's own catalog for vision caps."""

import logging
from types import SimpleNamespace

import pytest

import agent.image_routing as image_routing
import agent.models_dev as models_dev


@pytest.fixture(autouse=True)
def _catalog(monkeypatch):
    image_routing._first_party_fallback_warned.clear()
    known = {
        ("anthropic", "claude-opus-5-5"): SimpleNamespace(supports_vision=True, supports_tools=True),
        ("deepseek", "deepseek-v4"): SimpleNamespace(supports_vision=False, supports_tools=True),
    }
    monkeypatch.setattr(
        models_dev, "get_model_capabilities",
        lambda provider, model, allow_network=False: known.get((provider, model)),
    )
    monkeypatch.setattr(image_routing, "_resolve_inference_base_url", lambda cfg, provider: "")
    monkeypatch.setattr(image_routing, "_resolve_inference_api_key", lambda cfg, provider: "")
    monkeypatch.setattr(image_routing, "_should_probe_ollama_vision", lambda *a, **k: False)


MICU_CFG = {
    "model": {"provider": "micu", "default": "claude-opus-5-5"},
    "providers": {"micu": {"models": {"claude-opus-4-8": {"supports_vision": True}}}},
}


def test_unlisted_relay_claude_model_uses_anthropic_catalog(caplog):
    caplog.set_level(logging.WARNING, logger="agent.image_routing")
    assert image_routing._lookup_supports_vision("micu", "claude-opus-5-5", MICU_CFG) is True
    assert image_routing._lookup_supports_vision("micu", "claude-opus-5-5", MICU_CFG) is True
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert "providers.micu.models" in warnings[0]


def test_vendor_catalog_can_say_no_vision():
    assert image_routing._lookup_supports_vision("relay", "deepseek-v4", {}) is False


def test_user_declaration_still_wins():
    cfg = {"providers": {"micu": {"models": {"claude-opus-5-5": {"supports_vision": False}}}}}
    assert image_routing._lookup_supports_vision("micu", "claude-opus-5-5", cfg) is False


def test_unknown_model_stays_unknown():
    assert image_routing._lookup_supports_vision("micu", "my-private-model", MICU_CFG) is None
