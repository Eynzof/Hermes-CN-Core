"""Behavior contracts for non-blocking model validation and switching (CN-fork P-211 / H198).

Verifies:
1. Providers declaring ``ProviderProfile.supports_model_listing=False`` (real mirrored
   ``google-ai-ultra`` plugin, bundled ``vertex``, bundled ``bedrock``) never invoke generic
   HTTP ``/models`` probes (``fetch_api_models`` / ``probe_api_models``) when using their
   canonical endpoints; ``google-ai-ultra`` and ``vertex`` validate offline against their
   static catalogs (including ``normalize_model_id`` retired aliases and clear soft-accept
   copy for unlisted models), ``bedrock`` falls through to AWS SDK discovery
   (``_validate_bedrock``), and explicit custom relay ``base_url`` values still probe the relay.
2. ``hermes_cli.model_switch._build_switch_result`` / ``switch_model`` pass
   ``allow_network=False`` to ``get_model_capabilities`` and ``get_model_info`` so cold
   ``models.dev`` caches never trigger synchronous outbound HTTP requests on model switches.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

import pytest

from hermes_cli.models_validate import validate_requested_model
from tests.cn_plugin_mirror.conftest import load_mirror_plugin


_FAKE_DPOP_JWK = {
    "kty": "EC",
    "crv": "P-256",
    "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
    "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
    "d": "jpsQnnGQmL-YBIffH1BSy64-1234567890abcdef123",
}


def _register_temp_profile(monkeypatch, profile):
    """Register *profile* across providers + auth + catalog registries, restored on teardown."""
    import providers
    from hermes_cli import auth, auth_plugin_providers, models, models_catalog_static, runtime_provider

    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    monkeypatch.setattr(providers, "_ALIASES", dict(providers._ALIASES))
    monkeypatch.setattr(providers, "_SOURCES", dict(providers._SOURCES))
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None, raising=False)
    scoped_registry = auth_plugin_providers.HomeScopedRegistry(dict(auth.PROVIDER_REGISTRY))
    monkeypatch.setattr(auth, "PROVIDER_REGISTRY", scoped_registry)
    monkeypatch.setattr(runtime_provider, "PROVIDER_REGISTRY", scoped_registry)
    monkeypatch.setattr(
        auth_plugin_providers,
        "PLUGIN_MIRRORED_PROVIDERS",
        set(auth_plugin_providers.PLUGIN_MIRRORED_PROVIDERS),
    )
    monkeypatch.setattr(
        models_catalog_static,
        "CANONICAL_PROVIDERS",
        list(models_catalog_static.CANONICAL_PROVIDERS),
    )
    monkeypatch.setattr(
        models_catalog_static,
        "_canonical_slugs",
        set(models_catalog_static._canonical_slugs),
    )
    monkeypatch.setattr(
        models_catalog_static,
        "_PROVIDER_LABELS",
        dict(models_catalog_static._PROVIDER_LABELS),
    )
    monkeypatch.setattr(models, "CANONICAL_PROVIDERS", models_catalog_static.CANONICAL_PROVIDERS)
    monkeypatch.setattr(models, "_PROVIDER_LABELS", models_catalog_static._PROVIDER_LABELS)

    providers.register_provider(profile)
    auth_plugin_providers.register_plugin_provider(profile)
    models_catalog_static.sync_plugin_provider_catalog()
    return profile


@pytest.fixture
def google_ultra_registered(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with the real mirrored ``google-ai-ultra`` profile registered."""
    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        "model:\n  provider: deepseek\n  default: deepseek-chat\nmoa:\n  presets: {}\n",
        encoding="utf-8",
    )

    account_mod = load_mirror_plugin("google", "account")
    account_auth = load_mirror_plugin("google", "account_auth")
    account_store = load_mirror_plugin("google", "account_store")
    error_policy = load_mirror_plugin("google", "error_policy")

    def _no_keychain():
        raise account_store.KeychainUnavailable("test-file-fallback")

    monkeypatch.setattr(account_store, "detect_os_keychain", _no_keychain)
    profile = _register_temp_profile(monkeypatch, account_mod.google_ai_ultra)

    now = int(time.time())
    store_path = home / "credentials" / "google_accounts.json"
    store = account_store.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)
    store.save_account(
        account_store.GoogleAccountRecord(
            sub="google-sub-p211",
            email="tester@example.com",
            client_id="test-client-id",
            refresh_token="1//test-refresh-token",
            refresh_token_expires_at=now + 7 * 86_400,
            access_token="ya29.test-access-token",
            expires_at=now + 3600,
            dpop_jwk_private=dict(_FAKE_DPOP_JWK),
            granted_scopes=("openid", "email"),
        )
    )
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool

    pool = load_pool("google-ai-ultra")
    pool.add_entry(
        PooledCredential(
            provider="google-ai-ultra",
            id="gultra1",
            label="tester@example.com",
            auth_type=AUTH_TYPE_OAUTH,
            priority=0,
            source=account_auth.POOL_SOURCE,
            access_token="ya29.test-access-token",
            refresh_token="1//test-refresh-token",
            expires_at_ms=(now + 3600) * 1000,
            base_url=profile.base_url,
            extra={
                "google_sub": "google-sub-p211",
                "email": "tester@example.com",
                "client_id": "test-client-id",
                "granted_scopes": ["openid", "email"],
                "storage_backend": "file",
            },
        )
    )
    return {
        "home": home,
        "profile": profile,
        "release_models": list(error_policy.RELEASE_MODELS),
    }


def _forbid_http_listing_probes(monkeypatch):
    """Fail immediately if any generic HTTP /models listing probe runs."""
    def _boom(*args, **kwargs):
        raise AssertionError(f"Unexpected HTTP model-listing probe: args={args!r}, kwargs={kwargs!r}")

    monkeypatch.setattr("hermes_cli.models.fetch_api_models", _boom)
    monkeypatch.setattr("hermes_cli.models.probe_api_models", _boom)
    monkeypatch.setattr("hermes_cli.models._urlopen_model_catalog_request", _boom)


def _reset_cold_models_dev(monkeypatch) -> list[tuple[tuple, dict]]:
    """Reset in-memory models.dev cache + retry backoff and record/forbid outbound requests.get."""
    from agent import models_dev

    monkeypatch.setattr(models_dev, "_models_dev_cache", {})
    monkeypatch.setattr(models_dev, "_models_dev_cache_time", 0.0)
    monkeypatch.setattr(models_dev, "_models_dev_retry_after", 0.0)

    network_calls: list[tuple[tuple, dict]] = []

    def _forbid_network(*args, **kwargs):
        network_calls.append((args, kwargs))
        raise AssertionError("models.dev synchronous network fetch must not run during switch_model")

    monkeypatch.setattr("agent.models_dev.requests.get", _forbid_network)
    return network_calls


def test_google_ai_ultra_validate_and_switch_zero_network_probes(google_ultra_registered, monkeypatch):
    """Real google-ai-ultra validation and cold-cache switch_model complete with 0 HTTP probes."""
    from hermes_cli.model_switch import switch_model

    profile = google_ultra_registered["profile"]
    assert profile.supports_model_listing is False
    assert "gemini-4-neon" in google_ultra_registered["release_models"]

    _forbid_http_listing_probes(monkeypatch)
    network_calls = _reset_cold_models_dev(monkeypatch)

    for base_url in (profile.base_url, profile.base_url + "/", None):
        verdict = validate_requested_model(
            "gemini-4-neon",
            "google-ai-ultra",
            api_key="ya29.test-access-token",
            base_url=base_url,
        )
        assert verdict["accepted"] is True, base_url
        assert verdict["persist"] is True, base_url
        assert verdict["recognized"] is True, base_url
        assert verdict["message"] is None, base_url

    result = switch_model(
        "gemini-4-neon",
        current_provider="deepseek",
        current_model="deepseek-chat",
        explicit_provider="google-ai-ultra",
    )
    assert result.success is True
    assert result.target_provider == "google-ai-ultra"
    assert result.new_model == "gemini-4-neon"
    assert result.warning_message == ""
    assert network_calls == []


def test_no_listing_profile_base_url_normalization_handles_case_and_default_port(
    google_ultra_registered, monkeypatch
):
    """P2-1: case variants and explicit default port (:443) match profile.base_url without probing."""
    from providers import get_provider_profile

    _forbid_http_listing_probes(monkeypatch)

    for url in (
        "HTTPS://GENERATIVELANGUAGE.GOOGLEAPIS.COM/v1beta",
        "https://generativelanguage.googleapis.com:443/v1beta",
        "HTTPS://GENERATIVELANGUAGE.GOOGLEAPIS.COM:443/v1beta/",
        " https://generativelanguage.googleapis.com/v1beta/ ",
    ):
        verdict = validate_requested_model(
            "gemini-4-neon",
            "google-ai-ultra",
            api_key="ya29.test-access-token",
            base_url=url,
        )
        assert verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}, url

    vertex_profile = get_provider_profile("vertex")
    assert vertex_profile is not None
    verdict = validate_requested_model(
        "google/gemini-4-neon",
        "vertex",
        api_key="tok",
        base_url="HTTPS://AIPLATFORM.GOOGLEAPIS.COM:443/",
    )
    assert verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}

    # Non-default port is a distinct custom relay endpoint and still probes /models.
    probed: list[str | None] = []
    monkeypatch.setattr(
        "hermes_cli.models.fetch_api_models",
        lambda _key, base_url, **_kw: (probed.append(base_url), ["relay-model"])[1],
    )
    custom_port_url = "https://generativelanguage.googleapis.com:8443/v1beta"
    relay_verdict = validate_requested_model(
        "relay-model",
        "google-ai-ultra",
        api_key="k",
        base_url=custom_port_url,
    )
    assert relay_verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}
    assert probed == [custom_port_url]


def test_anthropic_messages_mode_honors_supports_model_listing_false(google_ultra_registered, monkeypatch):
    """P2-2: api_mode='anthropic_messages' must not probe /models for supports_model_listing=False providers."""
    from providers import get_provider_profile

    _forbid_http_listing_probes(monkeypatch)

    discovered_regions: list[str] = []

    def _fake_discover(region: str, provider_filter=None):
        discovered_regions.append(region)
        return [{"id": "us.anthropic.claude-sonnet-5"}]

    monkeypatch.setattr("agent.bedrock_adapter.resolve_bedrock_runtime_region", lambda *_a, **_k: "us-east-1")
    monkeypatch.setattr("agent.bedrock_adapter.discover_bedrock_models", _fake_discover)

    bedrock_profile = get_provider_profile("bedrock")
    assert bedrock_profile is not None
    bedrock_verdict = validate_requested_model(
        "us.anthropic.claude-sonnet-5",
        "bedrock",
        api_key="aws-sdk",
        base_url=bedrock_profile.base_url,
        api_mode="anthropic_messages",
    )
    assert bedrock_verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}
    assert discovered_regions == ["us-east-1"]

    ultra_profile = google_ultra_registered["profile"]
    ultra_verdict = validate_requested_model(
        "gemini-4-neon",
        "google-ai-ultra",
        api_key="ya29.test-access-token",
        base_url=ultra_profile.base_url,
        api_mode="anthropic_messages",
    )
    assert ultra_verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}

    # Explicit custom relay with api_mode="anthropic_messages" keeps probing /models.
    probed: list[tuple[str | None, str | None]] = []

    def _fake_fetch(_key, base_url, **kwargs):
        probed.append((base_url, kwargs.get("api_mode")))
        return ["relay-claude"]

    monkeypatch.setattr("hermes_cli.models.fetch_api_models", _fake_fetch)
    relay_url = "https://relay.example.invalid/anthropic"
    relay_verdict = validate_requested_model(
        "relay-claude",
        "bedrock",
        api_key="k",
        base_url=relay_url,
        api_mode="anthropic_messages",
    )
    assert relay_verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}
    assert probed == [(relay_url, "anthropic_messages")]


def test_google_ai_ultra_retired_alias_and_unlisted_model_zero_network_probes(
    google_ultra_registered, monkeypatch
):
    """Retired alias resolves via normalize_model_id; unlisted model soft-accepts without unreachable copy."""
    profile = google_ultra_registered["profile"]
    _forbid_http_listing_probes(monkeypatch)

    retired = validate_requested_model(
        "gemini-4-argon",
        "google-ai-ultra",
        api_key="ya29.test-access-token",
        base_url=profile.base_url,
    )
    assert retired == {"accepted": True, "persist": True, "recognized": True, "message": None}

    unlisted = validate_requested_model(
        "gemini-9-experimental",
        "google-ai-ultra",
        api_key="ya29.test-access-token",
        base_url=profile.base_url,
    )
    assert unlisted["accepted"] is True
    assert unlisted["persist"] is True
    assert unlisted["recognized"] is False
    msg = unlisted["message"] or ""
    assert msg.startswith("Note:")
    assert "endpoint was unreachable" not in msg.lower()
    assert "could not reach" not in msg.lower()

    near_typo = validate_requested_model(
        "gemini-4-neom",
        "google-ai-ultra",
        api_key="ya29.test-access-token",
        base_url=profile.base_url,
    )
    assert near_typo["accepted"] is True
    assert near_typo["persist"] is True
    assert near_typo["recognized"] is False
    assert "gemini-4-neon" in (near_typo["message"] or "")
    assert "endpoint was unreachable" not in (near_typo["message"] or "").lower()


def test_vertex_validate_zero_network_probes_for_canonical_and_regional_endpoints(monkeypatch):
    """Bundled vertex (supports_model_listing=False) validates against its static catalog with 0 HTTP probes."""
    from providers import get_provider_profile
    from hermes_cli.models import provider_model_ids

    profile = get_provider_profile("vertex")
    assert profile is not None
    assert profile.supports_model_listing is False
    known_model = provider_model_ids("vertex")[0]

    _forbid_http_listing_probes(monkeypatch)

    for base_url in (
        None,
        profile.base_url,
        "https://aiplatform.googleapis.com/v1beta1/projects/my-proj/locations/global/endpoints/openapi",
        "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-proj/locations/us-central1/endpoints/openapi",
    ):
        verdict = validate_requested_model(known_model, "vertex", api_key="tok", base_url=base_url)
        assert verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}, base_url

    unlisted = validate_requested_model(
        "google/gemini-9-experimental",
        "vertex",
        api_key="tok",
        base_url=profile.base_url,
    )
    assert unlisted["accepted"] is True
    assert unlisted["persist"] is True
    assert unlisted["recognized"] is False
    assert "endpoint was unreachable" not in (unlisted["message"] or "").lower()


def test_bedrock_falls_through_to_aws_discovery_without_generic_http_probe(monkeypatch):
    """Bedrock skips generic /models HTTP probing and still reaches _validate_bedrock AWS discovery."""
    from providers import get_provider_profile

    profile = get_provider_profile("bedrock")
    assert profile is not None
    assert profile.supports_model_listing is False

    _forbid_http_listing_probes(monkeypatch)

    discovered_calls: list[str] = []

    def _fake_discover(region: str, provider_filter=None):
        discovered_calls.append(region)
        return [{"id": "eu.anthropic.claude-sonnet-5"}]

    monkeypatch.setattr("agent.bedrock_adapter.resolve_bedrock_runtime_region", lambda *_a, **_k: "eu-central-1")
    monkeypatch.setattr("agent.bedrock_adapter.discover_bedrock_models", _fake_discover)

    for base_url in (None, profile.base_url, "https://bedrock-runtime.eu-central-1.amazonaws.com"):
        verdict = validate_requested_model(
            "eu.anthropic.claude-sonnet-5",
            "bedrock",
            api_key="aws-sdk",
            base_url=base_url,
        )
        assert verdict == {"accepted": True, "persist": True, "recognized": True, "message": None}, base_url

    assert discovered_calls == ["eu-central-1", "eu-central-1", "eu-central-1"]

    unlisted = validate_requested_model(
        "custom.inference.profile",
        "bedrock",
        api_key="aws-sdk",
        base_url="https://bedrock-runtime.eu-central-1.amazonaws.com",
    )
    assert unlisted["accepted"] is True
    assert unlisted["persist"] is True
    assert unlisted["recognized"] is False
    assert "Bedrock model discovery" in (unlisted["message"] or "")


def test_no_listing_profile_custom_relay_base_url_still_probes_relay(google_ultra_registered, monkeypatch):
    """Explicit non-default relay base_url on supports_model_listing=False providers still probes /models."""
    relay_url = "https://relay.example.invalid/v1"
    probed: list[tuple[str | None, str | None]] = []

    def _fake_fetch(api_key, base_url, **_kwargs):
        probed.append((api_key, base_url))
        return ["relay-model-1"]

    monkeypatch.setattr("hermes_cli.models.fetch_api_models", _fake_fetch)

    for provider in ("google-ai-ultra", "vertex"):
        probed.clear()
        accepted = validate_requested_model("relay-model-1", provider, api_key="k", base_url=relay_url)
        assert accepted == {"accepted": True, "persist": True, "recognized": True, "message": None}
        assert probed == [("k", relay_url)]

        rejected = validate_requested_model("missing-on-relay", provider, api_key="k", base_url=relay_url)
        assert rejected["accepted"] is False


def test_build_switch_result_never_fetches_models_dev_over_network_on_cold_cache(tmp_path, monkeypatch):
    """switch_model never fetches models.dev over HTTP on a completely cold cache (standalone safe)."""
    from agent import models_dev
    from hermes_cli import model_switch

    home = tmp_path / "cold-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    network_calls = _reset_cold_models_dev(monkeypatch)

    cap_allow_network: list[bool] = []
    info_allow_network: list[bool] = []
    real_get_caps = models_dev.get_model_capabilities
    real_get_info = models_dev.get_model_info

    def _spy_caps(provider, model, *, allow_network=False, **kwargs):
        cap_allow_network.append(allow_network)
        return real_get_caps(provider, model, allow_network=allow_network, **kwargs)

    def _spy_info(provider_id, model_id, *, allow_network=False, **kwargs):
        info_allow_network.append(allow_network)
        return real_get_info(provider_id, model_id, allow_network=allow_network, **kwargs)

    monkeypatch.setattr(model_switch, "get_model_capabilities", _spy_caps)
    monkeypatch.setattr(model_switch, "get_model_info", _spy_info)

    with (
        patch(
            "hermes_cli.runtime_provider.resolve_runtime_provider",
            return_value={
                "api_key": "sk-ant-test",
                "base_url": "https://api.anthropic.com",
                "api_mode": "anthropic_messages",
            },
        ),
        patch(
            "hermes_cli.models_validate.validate_requested_model",
            return_value={"accepted": True, "persist": True, "recognized": True, "message": None},
        ),
    ):
        result = model_switch.switch_model(
            "claude-opus-4-6",
            current_provider="openai",
            current_model="gpt-5.4",
            explicit_provider="anthropic",
        )

    assert result.success is True
    assert network_calls == []
    assert cap_allow_network == [False]
    assert info_allow_network == [False]
    # Bundled models_dev snapshot still supplies metadata offline.
    assert result.capabilities is not None
    assert result.model_info is not None


def test_switch_model_aggregator_and_provider_helpers_zero_models_dev_http_on_cold_cache(tmp_path, monkeypatch):
    """Aggregator switch_model (list_provider_models + determine_api_mode + resolve_provider_full) stays offline."""
    from agent.models_dev import list_provider_models
    from hermes_cli import model_switch
    from hermes_cli.providers import determine_api_mode, resolve_provider_full

    home = tmp_path / "cold-agg-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    network_calls = _reset_cold_models_dev(monkeypatch)

    assert resolve_provider_full("anthropic", allow_network=False) is not None
    assert determine_api_mode("anthropic", allow_network=False) == "anthropic_messages"
    listed_or_model = list_provider_models("openrouter", allow_network=False)[0]
    # Re-zero in-memory cache so switch_model itself enters completely cold.
    network_calls = _reset_cold_models_dev(monkeypatch)

    with (
        patch(
            "hermes_cli.runtime_provider.resolve_runtime_provider",
            return_value={
                "api_key": "sk-or-test",
                "base_url": "https://openrouter.ai/api/v1",
                "api_mode": "chat_completions",
            },
        ),
        patch(
            "hermes_cli.models_validate.validate_requested_model",
            return_value={"accepted": True, "persist": True, "recognized": True, "message": None},
        ),
    ):
        result = model_switch.switch_model(
            listed_or_model,
            current_provider="openrouter",
            current_model="openai/gpt-5.4",
            current_base_url="https://openrouter.ai/api/v1",
            current_api_key="sk-or-test",
        )

    assert result.success is True
    assert result.new_model == listed_or_model
    assert network_calls == []
