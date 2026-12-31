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

    def read(provider, model, *, settings=None, **config):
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
        assert (data["provider"], data["model"]) == (provider, model)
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
