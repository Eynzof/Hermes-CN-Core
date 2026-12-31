"""Regression tests for custom/main fallback resolving named custom providers (P-236).

When a profile's main model is a named custom provider (``model.provider: custom:<slug>`` defined
under ``providers:`` in ``config.yaml``, or inline under ``model:``) and an explicit auxiliary
task (such as ``auxiliary.vision``) fails and falls back to the main model, ``resolve_provider_client``
may receive bare ``custom`` or ``main`` (for example after ``set_runtime_main("custom", ...,
requested_provider="custom:<slug>")``). It must resolve the named custom provider's real endpoint
and credentials from that profile instead of failing with
``custom/main requested but no endpoint credentials found``.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import hermes_yaml as yaml


@pytest.fixture(autouse=True)
def _clean_aux_state(tmp_path: Path, monkeypatch):
    from agent import auxiliary_client as ac

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    ac.clear_runtime_main()
    ac._client_cache.clear()
    yield home
    ac.clear_runtime_main()
    ac._client_cache.clear()


def _write_cfg(home: Path, data: dict) -> None:
    (home / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def test_custom_and_main_resolve_named_custom_provider_from_providers_dict(
    _clean_aux_state: Path, monkeypatch,
):
    from agent.auxiliary_client import resolve_provider_client, scoped_runtime_main

    home = _clean_aux_state
    monkeypatch.setenv("RELAY_GROK_API_KEY", "sk-relay-grok-secret")
    _write_cfg(home, {
        "model": {"provider": "custom:relay_grok", "default": "grok-4"},
        "providers": {
            "relay_grok": {
                "name": "Relay Grok",
                "base_url": "https://relay-grok.example/v1",
                "key_env": "RELAY_GROK_API_KEY",
                "default_model": "grok-4",
            },
        },
    })

    # 1. Outside a live turn (config.yaml alone): bare "custom" resolves the named main provider.
    client_cfg, model_cfg = resolve_provider_client("custom", "grok-4")
    assert client_cfg is not None
    assert model_cfg == "grok-4"
    assert str(client_cfg.base_url).rstrip("/") == "https://relay-grok.example/v1"
    assert client_cfg.api_key == "sk-relay-grok-secret"

    # 2. Inside a live turn where resolve_runtime_provider stamped provider="custom" and
    # requested_provider="custom:relay_grok": both "custom" and "main" must resolve cleanly.
    live_runtime = {
        "provider": "custom",
        "requested_provider": "custom:relay_grok",
        "model": "grok-4",
        "base_url": "https://relay-grok.example/v1",
        "api_key": "sk-relay-grok-secret",
    }
    with scoped_runtime_main(live_runtime):
        for req_provider in ("custom", "main"):
            client, model = resolve_provider_client(req_provider, "grok-4")
            assert client is not None, req_provider
            assert model == "grok-4"
            assert str(client.base_url).rstrip("/") == "https://relay-grok.example/v1"
            assert client.api_key == "sk-relay-grok-secret"


def test_explicit_vision_connection_failure_falls_back_to_named_custom_main_model(
    _clean_aux_state: Path, monkeypatch, caplog,
):
    """End-to-end: explicit auxiliary.vision fails to connect during a turn on custom:relay_grok
    -> recovery ladder falls back to main model -> resolves providers.relay_grok and succeeds."""
    import openai
    from agent.auxiliary_client import call_llm, scoped_runtime_main

    home = _clean_aux_state
    monkeypatch.setenv("RELAY_GROK_API_KEY", "sk-relay-grok-secret")
    _write_cfg(home, {
        "model": {"provider": "custom:relay_grok", "default": "grok-4"},
        "providers": {
            "relay_grok": {
                "name": "Relay Grok",
                "base_url": "https://relay-grok.example/v1",
                "key_env": "RELAY_GROK_API_KEY",
                "default_model": "grok-4",
            },
            "broken_vision": {
                "name": "Broken Vision",
                "base_url": "https://broken-vision.example/v1",
                "api_key": "sk-broken-vision",
                "default_model": "broken-vl",
            },
        },
        "auxiliary": {
            "vision": {
                "provider": "custom:broken_vision",
                "model": "broken-vl",
            },
        },
    })

    calls: list[tuple[str, str, str]] = []
    ok_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="image described by grok-4"), finish_reason="stop")],
        usage=None,
    )

    def fake_openai(*, api_key: str, base_url: str, **kwargs):
        client = MagicMock()
        client.api_key = api_key
        client.base_url = base_url

        def _create(**req_kwargs):
            calls.append((base_url, api_key, req_kwargs.get("model", "")))
            if "broken-vision.example" in base_url:
                raise openai.APIConnectionError(request=MagicMock())
            return ok_resp

        client.chat.completions.create.side_effect = _create
        return client

    live_runtime = {
        "provider": "custom",
        "requested_provider": "custom:relay_grok",
        "model": "grok-4",
        "base_url": "https://relay-grok.example/v1",
        "api_key": "sk-relay-grok-secret",
    }
    with (
        patch("agent.auxiliary_client._create_openai_client", side_effect=fake_openai),
        scoped_runtime_main(live_runtime),
        caplog.at_level("WARNING", "agent.auxiliary_client"),
    ):
        resp = call_llm(
            task="vision",
            messages=[{"role": "user", "content": "describe image"}],
            max_tokens=64,
        )

    assert resp.choices[0].message.content == "image described by grok-4"
    assert len(calls) >= 2
    assert all(c == ("https://broken-vision.example/v1", "sk-broken-vision", "broken-vl") for c in calls[:-1])
    assert calls[-1] == ("https://relay-grok.example/v1", "sk-relay-grok-secret", "grok-4")
    assert not any("no endpoint credentials found" in r.getMessage() for r in caplog.records)


def test_custom_fallback_resolves_legacy_inline_model_custom_slug(_clean_aux_state: Path):
    from agent.auxiliary_client import resolve_provider_client, scoped_runtime_main

    home = _clean_aux_state
    _write_cfg(home, {
        "model": {
            "provider": "custom:relay_inline",
            "default": "grok-4",
            "base_url": "https://inline-relay.example/v1",
            "api_key": "sk-inline-secret",
        },
    })

    with scoped_runtime_main({"provider": "custom", "requested_provider": "custom:relay_inline", "model": "grok-4"}):
        client, model = resolve_provider_client("custom", "grok-4")

    assert client is not None
    assert model == "grok-4"
    assert str(client.base_url).rstrip("/") == "https://inline-relay.example/v1"
    assert client.api_key == "sk-inline-secret"


def test_custom_fallback_respects_active_profile_secret_scope(tmp_path: Path, monkeypatch):
    from agent.auxiliary_client import resolve_provider_client, scoped_runtime_main
    from agent.secret_scope import (
        build_profile_secret_scope,
        is_multiplex_active,
        reset_secret_scope,
        set_multiplex_active,
        set_secret_scope,
    )
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    default_home = tmp_path / "default_home"
    secondary_home = tmp_path / "secondary_home"
    default_home.mkdir()
    secondary_home.mkdir()

    (default_home / ".env").write_text("RELAY_GROK_API_KEY=sk-default-secret\n", encoding="utf-8")
    (secondary_home / ".env").write_text("RELAY_GROK_API_KEY=sk-secondary-secret\n", encoding="utf-8")
    _write_cfg(default_home, {
        "model": {"provider": "custom:relay_grok", "default": "grok-default"},
        "providers": {
            "relay_grok": {
                "name": "Default Relay",
                "base_url": "https://default-relay.example/v1",
                "key_env": "RELAY_GROK_API_KEY",
            },
        },
    })
    _write_cfg(secondary_home, {
        "model": {"provider": "custom:relay_grok", "default": "grok-secondary"},
        "providers": {
            "relay_grok": {
                "name": "Secondary Relay",
                "base_url": "https://secondary-relay.example/v1",
                "key_env": "RELAY_GROK_API_KEY",
            },
        },
    })

    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setenv("RELAY_GROK_API_KEY", "sk-default-secret")

    prev_mux = is_multiplex_active()
    set_multiplex_active(True)
    home_tok = set_hermes_home_override(str(secondary_home))
    sec_tok = set_secret_scope(
        build_profile_secret_scope(secondary_home),
        profile_home=str(secondary_home),
    )
    try:
        with scoped_runtime_main({"provider": "custom", "requested_provider": "custom:relay_grok", "model": "grok-secondary"}):
            client, model = resolve_provider_client("custom", "grok-secondary")
    finally:
        reset_secret_scope(sec_tok)
        reset_hermes_home_override(home_tok)
        set_multiplex_active(prev_mux)

    assert client is not None
    assert model == "grok-secondary"
    assert str(client.base_url).rstrip("/") == "https://secondary-relay.example/v1"
    assert client.api_key == "sk-secondary-secret"


def test_local_server_alias_does_not_hijack_named_custom_main_provider(_clean_aux_state: Path):
    """Explicit bare 'ollama' with no ollama provider or base_url must not silently route to
    the main cloud custom:<slug> provider."""
    from agent.auxiliary_client import resolve_provider_client

    home = _clean_aux_state
    _write_cfg(home, {
        "model": {"provider": "custom:relay_grok", "default": "grok-4"},
        "providers": {
            "relay_grok": {
                "name": "Relay Grok",
                "base_url": "https://relay-grok.example/v1",
                "api_key": "sk-relay",
            },
        },
    })

    client, model = resolve_provider_client("ollama", "llama3")
    assert client is None and model is None
