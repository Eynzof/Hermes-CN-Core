"""Behavior contracts for Hermes-managed plugin OAuth providers in ``explicit_only`` model pickers.

Regression for P-194: ``google-ai-ultra`` stores its PKCE+DPoP sign-in in ``GoogleAccountStore``
(OS keychain / ``$HERMES_HOME/credentials/google_accounts.json``). When another provider is active
in ``config.yaml``, Desktop's ``model.options(explicit_only=True)`` must keep ``google-ai-ultra``
and its ``RELEASE_MODELS`` while its grant is active (including when the 1h access token expired
but the 7-day refresh grant is still valid), hide it when signed out or grant-expired, and never
admit ambient/borrowed credentials (``qwen-oauth`` external CLI file, ``gh_cli`` pool entries, or
plugins without a Hermes-initiated login flow).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


_FAKE_DPOP_JWK = {
    "kty": "EC",
    "crv": "P-256",
    "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
    "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
    "d": "jpsQnnGQmL-YBIffH1BSy64-1234567890abcdef123",
}


def _ctx(provider: str = "deepseek", model: str = "deepseek-chat"):
    from hermes_cli.inventory import ConfigContext

    return ConfigContext(
        current_provider=provider,
        current_model=model,
        current_base_url="",
        user_providers={},
        custom_providers=[],
        excluded_providers=[],
    )


def _register_temp_profile(monkeypatch, profile):
    """Register *profile* through providers + auth + catalog registries, restored on teardown."""
    import providers
    from hermes_cli import auth, auth_plugin_providers, models, models_catalog_static

    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    monkeypatch.setattr(providers, "_ALIASES", dict(providers._ALIASES))
    monkeypatch.setattr(providers, "_SOURCES", dict(providers._SOURCES))
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None, raising=False)
    monkeypatch.setattr(auth, "PROVIDER_REGISTRY", auth_plugin_providers.HomeScopedRegistry(dict(auth.PROVIDER_REGISTRY)))
    monkeypatch.setattr(
        auth_plugin_providers,
        "PLUGIN_MIRRORED_PROVIDERS",
        set(auth_plugin_providers.PLUGIN_MIRRORED_PROVIDERS),
    )
    monkeypatch.setattr(models_catalog_static, "CANONICAL_PROVIDERS", list(models_catalog_static.CANONICAL_PROVIDERS))
    monkeypatch.setattr(models_catalog_static, "_canonical_slugs", set(models_catalog_static._canonical_slugs))
    monkeypatch.setattr(models_catalog_static, "_PROVIDER_LABELS", dict(models_catalog_static._PROVIDER_LABELS))
    monkeypatch.setattr(models, "CANONICAL_PROVIDERS", models_catalog_static.CANONICAL_PROVIDERS)
    monkeypatch.setattr(models, "_PROVIDER_LABELS", models_catalog_static._PROVIDER_LABELS)

    providers.register_provider(profile)
    auth_plugin_providers.register_plugin_provider(profile)
    models_catalog_static.sync_plugin_provider_catalog()
    return profile


@pytest.fixture
def google_ultra_env(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with the real mirrored ``google-ai-ultra`` plugin and file-backed store."""
    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        "model:\n  provider: deepseek\n  default: deepseek-chat\nmoa:\n  presets: {}\n",
        encoding="utf-8",
    )
    for key in (
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    account_mod = load_mirror_plugin("google", "account")
    account_auth = load_mirror_plugin("google", "account_auth")
    account_store = load_mirror_plugin("google", "account_store")
    error_policy = load_mirror_plugin("google", "error_policy")

    # Never touch the real OS keychain during tests.
    def _no_keychain():
        raise account_store.KeychainUnavailable("test-file-fallback")

    monkeypatch.setattr(account_store, "detect_os_keychain", _no_keychain)

    _register_temp_profile(monkeypatch, account_mod.google_ai_ultra)

    # Keep models.dev / local-runtime probes offline and hermetic.
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *a, **k: {})
    monkeypatch.setattr("hermes_cli.local_runtime.bootstrap.staged_model_ids", list)

    def _save_account(
        *,
        sub: str = "google-sub-1",
        email: str = "tester@example.com",
        access_token: str = "ya29.test-access-token",
        expires_at: int | None = None,
        refresh_token: str = "1//test-refresh-token",
        refresh_token_expires_at: int | None = None,
        target_home: Path | None = None,
    ):
        now = int(time.time())
        store_path = (target_home or home) / "credentials" / "google_accounts.json"
        store = account_store.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)
        return store.save_account(
            account_store.GoogleAccountRecord(
                sub=sub,
                email=email,
                client_id="test-client-id",
                refresh_token=refresh_token,
                refresh_token_expires_at=now + 7 * 86_400 if refresh_token_expires_at is None else refresh_token_expires_at,
                access_token=access_token,
                expires_at=now + 3600 if expires_at is None else expires_at,
                dpop_jwk_private=dict(_FAKE_DPOP_JWK),
                granted_scopes=("openid", "email"),
            )
        )

    return {
        "home": home,
        "tmp_path": tmp_path,
        "account_auth": account_auth,
        "account_store": account_store,
        "release_models": list(error_policy.RELEASE_MODELS),
        "save_account": _save_account,
    }


def test_google_account_uses_google_models_without_api_key_discovery(google_ultra_env, monkeypatch):
    """[CN-fork] P-233: sharing model metadata must not turn an Ultra plan into an API-key provider."""
    from agent import models_dev
    from hermes_cli.providers import get_provider
    from hermes_cli.model_switch import list_authenticated_providers

    snapshot = models_dev._load_bundled_snapshot()
    monkeypatch.setattr(models_dev, "fetch_models_dev", lambda *a, **k: snapshot)
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    account_ids = {"google-ai-ultra", "google-account"}
    for name in account_ids:
        provider = get_provider(name, allow_network=False)
        assert provider.auth_type == "oauth_external" and not provider.api_key_env_vars
        caps = models_dev.get_model_capabilities(name, "gemini-4-hydrogen", allow_network=False)
        assert caps is not None and caps.supports_vision is True
    rows = list_authenticated_providers(non_blocking_catalogs=True)
    assert not account_ids.intersection(row["slug"] for row in rows)


def test_google_ai_ultra_signed_in_appears_in_explicit_only_when_not_current_provider(google_ultra_env):
    """A signed-in ``google-ai-ultra`` account stored only in ``GoogleAccountStore`` (no auth.json
    pool entry, no env vars, different ``model.provider``) must appear in ``explicit_only=True``
    with all ``RELEASE_MODELS``."""
    from hermes_cli.auth import is_provider_explicitly_configured
    from hermes_cli.inventory import build_model_options_payload, build_models_payload

    google_ultra_env["save_account"]()
    ctx = _ctx(provider="deepseek", model="deepseek-chat")

    assert is_provider_explicitly_configured("google-ai-ultra") is True

    payload = build_models_payload(ctx, explicit_only=True)
    by_slug = {row["slug"]: row for row in payload["providers"]}
    assert "google-ai-ultra" in by_slug
    row = by_slug["google-ai-ultra"]
    assert row["is_current"] is False
    assert row["models"] == google_ultra_env["release_models"]

    options = build_model_options_payload(ctx, explicit_only=True)
    opt_by_slug = {r["slug"]: r for r in options["providers"]}
    assert "google-ai-ultra" in opt_by_slug
    assert opt_by_slug["google-ai-ultra"]["authenticated"] is True
    assert opt_by_slug["google-ai-ultra"]["models"] == google_ultra_env["release_models"]


def test_google_ai_ultra_expired_access_token_with_valid_refresh_grant_remains_visible(google_ultra_env):
    """Once the 1h access token expires while the 7-day refresh grant is still valid
    (``_is_grant_expired == False``), ``google_account_status()`` stays ``logged_in=True`` and
    ``google-ai-ultra`` remains visible in ``model.options(explicit_only=True)``."""
    from hermes_cli.auth import get_auth_status
    from hermes_cli.inventory import build_model_options_payload, build_models_payload
    from hermes_cli.model_switch import list_authenticated_providers

    now = int(time.time())
    google_ultra_env["save_account"](
        expires_at=now - 7200,
        refresh_token_expires_at=now + 5 * 86_400,
    )

    status = google_ultra_env["account_auth"].google_account_status()
    assert status["logged_in"] is True
    assert not status.get("expired")
    assert get_auth_status("google-ai-ultra")["logged_in"] is True

    authed_slugs = [r["slug"] for r in list_authenticated_providers(current_provider="deepseek")]
    assert "google-ai-ultra" in authed_slugs

    ctx = _ctx(provider="deepseek", model="deepseek-chat")
    for payload in (
        build_models_payload(ctx, explicit_only=True),
        build_model_options_payload(ctx, explicit_only=True),
    ):
        by_slug = {r["slug"]: r for r in payload["providers"]}
        assert "google-ai-ultra" in by_slug
        assert by_slug["google-ai-ultra"]["models"] == google_ultra_env["release_models"]


def test_google_ai_ultra_excluded_when_signed_out_or_grant_expired(google_ultra_env):
    """When signed out or when the 7-day Google grant has elapsed (even if a stale pool row or
    ``active_provider`` lingers in ``auth.json``), ``google-ai-ultra`` must be excluded."""
    from hermes_cli.auth import is_provider_explicitly_configured
    from hermes_cli.inventory import _filter_explicit_provider_rows, build_models_payload

    ctx = _ctx(provider="deepseek", model="deepseek-chat")

    # 1. Signed out (no credentials anywhere).
    assert is_provider_explicitly_configured("google-ai-ultra") is False
    payload_out = build_models_payload(ctx, explicit_only=True)
    assert "google-ai-ultra" not in [r["slug"] for r in payload_out["providers"]]

    # 2. 7-day grant expired, plus stale auth.json pool row and stale active_provider.
    now = int(time.time())
    google_ultra_env["save_account"](
        expires_at=now - 7200,
        refresh_token_expires_at=now - 60,
    )
    (google_ultra_env["home"] / "auth.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active_provider": "google-ai-ultra",
                "providers": {},
                "credential_pool": {
                    "google-ai-ultra": [
                        {
                            "id": "stale1",
                            "source": "manual:loopback_pkce",
                            "auth_type": "oauth",
                            "access_token": "ya29.stale",
                            "refresh_token": "keychain:google-sub-1",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    status = google_ultra_env["account_auth"].google_account_status()
    assert status["logged_in"] is False
    assert status["expired"] is True

    payload_exp = build_models_payload(ctx, explicit_only=True)
    assert "google-ai-ultra" not in [r["slug"] for r in payload_exp["providers"]]
    assert (
        _filter_explicit_provider_rows(
            [{"slug": "google-ai-ultra", "models": google_ultra_env["release_models"]}],
            ctx,
        )
        == []
    )


def test_qwen_oauth_external_cli_credentials_remain_filtered_by_explicit_only(google_ultra_env):
    """Ambient external CLI credentials (``~/.qwen/oauth_creds.json``) must still be discovered by
    ``list_authenticated_providers`` and strictly filtered out by ``explicit_only=True``."""
    from hermes_cli.auth import is_provider_explicitly_configured
    from hermes_cli.inventory import build_models_payload
    from hermes_cli.model_switch import list_authenticated_providers

    qwen_dir = google_ultra_env["tmp_path"] / ".qwen"
    qwen_dir.mkdir(parents=True, exist_ok=True)
    (qwen_dir / "oauth_creds.json").write_text(
        json.dumps(
            {
                "access_token": "qwen-ambient-token",
                "refresh_token": "qwen-ambient-refresh",
                "expiry_date": int((time.time() + 3600) * 1000),
            }
        ),
        encoding="utf-8",
    )

    authed = [r["slug"] for r in list_authenticated_providers(current_provider="deepseek")]
    assert "qwen-oauth" in authed
    assert is_provider_explicitly_configured("qwen-oauth") is False

    payload = build_models_payload(_ctx(provider="deepseek", model="deepseek-chat"), explicit_only=True)
    assert "qwen-oauth" not in [r["slug"] for r in payload["providers"]]


def test_non_hermes_or_ambient_oauth_plugins_and_builtins_are_not_bypassed(tmp_path, monkeypatch):
    """Security boundary: external-CLI-only ``oauth_external`` plugins (no Hermes login flow),
    ``ambient_credentials=True`` plugins, built-in OAuth providers, and ``gh_cli`` / Claude Code
    borrowed credentials must not be treated as explicitly configured."""
    from hermes_cli.auth import is_provider_explicitly_configured
    from hermes_cli.auth_plugin_providers import plugin_oauth_account_signed_in
    from hermes_cli.inventory import _filter_explicit_provider_rows
    from providers.base import ProviderProfile

    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        "model:\n  provider: deepseek\n  default: deepseek-chat\nmoa:\n  presets: {}\n",
        encoding="utf-8",
    )

    # Seed ambient/borrowed credentials to prove none of them slip through.
    (home / "auth.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active_provider": None,
                "providers": {},
                "credential_pool": {
                    "copilot": [
                        {
                            "id": "gh1",
                            "source": "gh_cli",
                            "auth_type": "api_key",
                            "access_token": "ghu_ambient",
                        }
                    ],
                    "qwen-oauth": [
                        {
                            "id": "qw1",
                            "source": "qwen-cli",
                            "auth_type": "oauth",
                            "access_token": "qwen_ambient",
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-ambient"}}),
        encoding="utf-8",
    )

    # 1. oauth_external plugin with account_status but NO start_pkce_login / start_device_login.
    _register_temp_profile(
        monkeypatch,
        ProviderProfile(
            name="external-cli-oauth",
            auth_type="oauth_external",
            base_url="https://external.invalid/v1",
            account_status=lambda: {"logged_in": True},
        ),
    )
    # 2. oauth_external plugin that declares ambient_credentials=True even with start_pkce_login.
    _register_temp_profile(
        monkeypatch,
        ProviderProfile(
            name="ambient-pkce-oauth",
            auth_type="oauth_external",
            base_url="https://ambient.invalid/v1",
            ambient_credentials=True,
            start_pkce_login=lambda: None,
            account_status=lambda: {"logged_in": True},
        ),
    )

    ctx = _ctx(provider="deepseek", model="deepseek-chat")
    for slug in (
        "external-cli-oauth",
        "ambient-pkce-oauth",
        "qwen-oauth",
        "openai-codex",
        "xai-oauth",
        "minimax-oauth",
        "copilot",
    ):
        assert plugin_oauth_account_signed_in(slug) is None
        assert is_provider_explicitly_configured(slug) is False
        assert _filter_explicit_provider_rows([{"slug": slug, "models": ["m1"]}], ctx) == []

    assert plugin_oauth_account_signed_in("anthropic") is None
    assert is_provider_explicitly_configured("anthropic") is False


def test_plugin_oauth_account_status_exception_fails_closed(tmp_path, monkeypatch):
    """A raising ``account_status()`` hook fails closed and never breaks explicit filtering."""
    from hermes_cli.auth_plugin_providers import plugin_oauth_account_signed_in
    from hermes_cli.inventory import _filter_explicit_provider_rows
    from providers.base import ProviderProfile

    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        "model:\n  provider: deepseek\n  default: deepseek-chat\nmoa:\n  presets: {}\n",
        encoding="utf-8",
    )

    def _broken_status() -> dict[str, Any]:
        raise RuntimeError("keychain locked")

    _register_temp_profile(
        monkeypatch,
        ProviderProfile(
            name="broken-pkce-oauth",
            auth_type="oauth_external",
            base_url="https://broken.invalid/v1",
            start_pkce_login=lambda: None,
            account_status=_broken_status,
        ),
    )

    assert plugin_oauth_account_signed_in("broken-pkce-oauth") is False
    assert (
        _filter_explicit_provider_rows(
            [{"slug": "broken-pkce-oauth", "models": ["m1"]}],
            _ctx(provider="deepseek", model="deepseek-chat"),
        )
        == []
    )


def test_google_ai_ultra_named_profile_inherits_root_sign_in_under_explicit_only(google_ultra_env, monkeypatch):
    """In a named profile without its own ``auth.json``, inheriting the default root profile's
    Google AI Ultra sign-in still surfaces ``google-ai-ultra`` under ``explicit_only=True``."""
    from hermes_cli.inventory import build_models_payload

    root = google_ultra_env["home"]
    google_ultra_env["save_account"](target_home=root)

    profile_home = root / "profiles" / "work"
    profile_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(profile_home))

    payload = build_models_payload(_ctx(provider="deepseek", model="deepseek-chat"), explicit_only=True)
    by_slug = {r["slug"]: r for r in payload["providers"]}
    assert "google-ai-ultra" in by_slug
    assert by_slug["google-ai-ultra"]["models"] == google_ultra_env["release_models"]
