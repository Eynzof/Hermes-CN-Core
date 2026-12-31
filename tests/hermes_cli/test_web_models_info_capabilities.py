"""[CN-fork] P-233: /api/model/info resolves vision for the selected profile offline."""

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from agent import models_dev
from hermes_cli import web_server
from hermes_cli.config import atomic_config_write
from hermes_cli.profiles import get_profile_dir


@pytest.fixture
def model_info(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(models_dev, "_models_dev_cache", {})
    monkeypatch.setattr(models_dev, "_models_dev_cache_time", 0.0)
    home = get_profile_dir("demo")
    home.mkdir(parents=True)
    client = TestClient(web_server.app)
    client.headers["Authorization"] = f"Bearer {web_server._SESSION_TOKEN}"

    def read(provider, model, *, settings=None, expected_route=None, **config):
        config["model"] = {"provider": provider, "default": model, **(settings or {})}
        atomic_config_write(home / "config.yaml", config)
        with (
            patch("requests.Session.send", side_effect=AssertionError("unexpected requests call")) as send,
            patch("httpx.HTTPTransport.handle_request", side_effect=AssertionError("unexpected HTTP probe")) as http,
        ):
            response = client.get("/api/model/info", params={"profile": "demo"})
        send.assert_not_called()
        http.assert_not_called()
        assert response.status_code == 200, response.text
        data = response.json()
        assert (data["provider"], data["model"]) == (expected_route or (provider, model))
        return data["capabilities"]

    return read


@pytest.mark.parametrize("provider", ["google-ai-ultra", "google-account", "micuapi"])
def test_gemini_vision_offline(model_info, provider, caplog):
    caps = model_info(provider, "gemini-4-hydrogen")
    assert caps.get("supports_vision") is True, caps
    assert caps["context_window"] > 0 and caps["supports_tools"] is True
    assert not any(r.name == "agent.image_routing" for r in caplog.records)


@pytest.mark.parametrize("base_url", ["https://relay.invalid/v1", "http://127.0.0.1:11434/v1"])
def test_text_only_vendor_model_on_a_relay(model_info, base_url):
    caps = model_info("packyapi", "deepseek-v4-pro", settings={"base_url": base_url})
    assert caps["supports_vision"] is False


@pytest.mark.parametrize("provider,model", [
    ("micuapi", "private-model"),
    ("nous", "gemini-4-hydrogen"),
    ("nous-portal", "gemini-4-hydrogen"),
    ("nousresearch", "gemini-4-hydrogen"),
])
def test_unknown_and_portal_models_do_not_borrow_capabilities(model_info, provider, model):
    assert model_info(provider, model) == {}


@pytest.mark.parametrize("vision", [True, False])
def test_provider_override_applies_without_a_catalog(model_info, vision):
    providers = {"relay": {"models": {"private": {"supports_vision": vision}}}}
    assert model_info("custom:relay", "private", providers=providers) == {"supports_vision": vision}


@pytest.mark.parametrize("vision", [True, False])
def test_main_override_wins_over_provider_and_keeps_other_fields(model_info, vision):
    model = "gemini-4-hydrogen"
    caps = model_info(
        "relay", model, settings={"supports_vision": vision},
        providers={"relay": {"models": {model: {"supports_vision": not vision}}}},
    )
    assert caps["supports_vision"] is vision and caps["supports_tools"] is True


def test_provider_override_disables_vendor_vision(model_info):
    model = "gemini-4-hydrogen"
    providers = {"relay": {"models": {model: {"supports_vision": "false"}}}}
    caps = model_info("relay", model, providers=providers)
    assert caps["supports_vision"] is False and caps["model_family"] == "gemini"


def test_canonical_provider_override(model_info):
    providers = {"nous": {"models": {"private": {"supports_vision": True}}}}
    assert model_info("nous-portal", "private", providers=providers) == {"supports_vision": True}


@pytest.mark.parametrize("config", [
    {"custom_providers": [{"name": "relay", "catalog_provider": "google"}]},
    {"providers": {"relay": {"catalog_provider": "google"}}},
])
def test_named_profile_catalog_and_model_overrides(model_info, config):
    model = "gemini-4-hydrogen"
    caps = model_info(
        "relay", model, **config, model_overrides={"relay": {model: {"context_window": 123456}}},
    )
    assert caps["supports_vision"] is True and caps["context_window"] == 123456


def test_vendor_fallback_reads_the_requested_profile(model_info):
    model = "gemini-4-hydrogen"
    caps = model_info("relay", model, model_overrides={"gemini": {model: {"supports_tools": False}}})
    assert caps["supports_vision"] is True and caps["supports_tools"] is False


@pytest.mark.parametrize("model,vision", [("gemini-4-hydrogen", True), ("deepseek-v4-pro", False)])
@pytest.mark.parametrize("scope", ["model", "_default"])
def test_partial_relay_override_only_fills_missing_vision(model_info, model, vision, scope):
    patch_fields = {"context_window": 123456, "supports_tools": False}
    overrides = {"micuapi": {model: patch_fields}} if scope == "model" else {"_default": patch_fields}
    caps = model_info("micuapi", model, model_overrides=overrides)
    assert caps["context_window"] == 123456 and caps["supports_tools"] is False
    assert caps["supports_vision"] is vision


def test_relay_explicit_vision_is_not_replaced_by_vendor(model_info):
    model = "gemini-4-hydrogen"
    caps = model_info("relay", model, model_overrides={"relay": {model: {"supports_vision": False}}})
    assert caps["supports_vision"] is False


@pytest.mark.parametrize("provider,model", [
    ("openai-codex", "gpt-6.2-astra-900k"),
    ("Gemini", "gemini-4-hydrogen"),
    ("aws-bedrock", "anthropic.claude-opus-4-6-v1"),
    ("claude-oauth", "claude-opus-4-8"),
])
def test_catalog_lookup_normalizes_only_the_lookup_identity(model_info, provider, model):
    caps = model_info(provider, model)
    assert caps.get("supports_vision") is True, caps
    assert caps["model_family"] and caps["max_output_tokens"]


def test_alias_override_layers_on_the_canonical_catalog(model_info):
    model = "claude-opus-4-8"
    caps = model_info("claude-oauth", model, model_overrides={
        "anthropic": {model: {"context_window": 234567, "supports_vision": False}},
        "claude-oauth": {model: {"context_window": 123456}},
    })
    assert caps["context_window"] == 123456 and caps["supports_vision"] is False
    assert caps["model_family"] and caps["max_output_tokens"]


def test_case_sensitive_custom_catalog_is_still_used(model_info):
    # This wire ID has no vendor prefix the relay fallback can infer.
    caps = model_info("MixedCase", "anthropic.claude-opus-4-6-v1",
                      providers={"MixedCase": {"catalog_provider": "amazon-bedrock"}})
    assert caps["supports_vision"] is True and caps["model_family"]


@pytest.mark.parametrize("vision", [True, False])
def test_free_tier_does_not_inherit_the_saved_models_vision(model_info, monkeypatch, vision):
    monkeypatch.setattr("hermes_cli.anon_auth.free_tier_route", lambda: True)
    caps = model_info("auto", "gemini-4-hydrogen", settings={"supports_vision": vision},
                      expected_route=("nous", "nous/welcome"))
    assert caps.get("supports_vision") is None
