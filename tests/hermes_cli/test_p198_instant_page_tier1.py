"""[CN-fork] P-198 regression suite: Tier-1 instant page loading Core fixes.

Covers all five Core bottlenecks addressed by P-198:
1. Lock-free read-only GET endpoints (/api/config, /api/env, /api/providers/oauth,
   /api/model/info, /api/model/moa, /api/skills) must not contend on _SKILLS_PROFILE_LOCK.
2. Passive get_qwen_auth_status() must be strictly local/read-only (zero network calls).
3. OAuth status cache keys by (hermes_home_key(), auth_files_mtime_stamp) for multi-profile
   isolation and immediate invalidation on external auth.json / .anthropic_oauth.json edits.
4. Boot prewarm calls refresh_platform_plugins() + plugin_entries() + providers.list_providers();
   _channel_managed_env_keys() is manifest-only, memoized, and imports zero adapter modules.
5. Non-blocking model options (build_model_options_payload(..., refresh=False)) makes zero
   blocking network calls to models.dev or model_catalog.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def _authed_headers():
    from hermes_cli import web_server

    return {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}


# ---------------------------------------------------------------------------
# 1. Lock-free read-only GET concurrency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slow_oauth_probe_does_not_block_concurrent_config_and_env(
    monkeypatch, _isolate_hermes_home
):
    """A slow /api/providers/oauth probe must not head-of-line block /api/config or /api/env."""
    from hermes_cli import web_server
    import hermes_cli.web_routers.oauth as oauth_router

    oauth_entered = threading.Event()
    release_oauth = threading.Event()

    def _blocking_catalog():
        return [
            {
                "id": "slow-test",
                "name": "Slow Test",
                "flow": "external",
                "cli_command": "hermes auth add slow-test",
                "docs_url": "",
                "status_fn": None,
                "card_extras": {},
            }
        ]

    def _blocking_statuses(_catalog):
        oauth_entered.set()
        release_oauth.wait(10.0)
        return [{"logged_in": False}]

    monkeypatch.setattr(oauth_router, "_build_oauth_catalog", _blocking_catalog)
    monkeypatch.setattr(oauth_router, "_resolve_provider_statuses", _blocking_statuses)

    transport = httpx.ASGITransport(app=web_server.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers=_authed_headers()
    ) as client:
        oauth_task = asyncio.create_task(client.get("/api/providers/oauth"))
        loop = asyncio.get_running_loop()
        entered = await loop.run_in_executor(None, oauth_entered.wait, 5.0)
        assert entered, "slow OAuth handler never entered its probe"

        try:
            cfg_resp, env_resp = await asyncio.wait_for(
                asyncio.gather(client.get("/api/config"), client.get("/api/env")),
                timeout=2.0,
            )
        finally:
            release_oauth.set()

        oauth_resp = await asyncio.wait_for(oauth_task, timeout=5.0)

    assert cfg_resp.status_code == 200
    assert env_resp.status_code == 200
    assert oauth_resp.status_code == 200


@pytest.mark.asyncio
async def test_read_only_gets_do_not_wait_on_skills_profile_lock(
    monkeypatch, _isolate_hermes_home
):
    """Holding _SKILLS_PROFILE_LOCK must not stall pure read-only GET endpoints."""
    from hermes_cli import web_server
    import hermes_cli.web_routers.models as models_router
    import hermes_cli.web_routers.oauth as oauth_router
    import hermes_cli.web_server_profiles as profiles_mod

    monkeypatch.setattr(oauth_router, "_build_oauth_catalog", list)
    monkeypatch.setattr(models_router, "_bounded_context_length_probe", lambda *a, **k: 0)

    acquired = threading.Event()
    release = threading.Event()

    def _lock_holder():
        with profiles_mod._SKILLS_PROFILE_LOCK:
            acquired.set()
            release.wait(10.0)

    holder = threading.Thread(target=_lock_holder, daemon=True)
    holder.start()
    loop = asyncio.get_running_loop()
    assert await loop.run_in_executor(None, acquired.wait, 5.0)

    transport = httpx.ASGITransport(app=web_server.app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=_authed_headers()
        ) as client:
            responses = await asyncio.wait_for(
                asyncio.gather(
                    client.get("/api/config"),
                    client.get("/api/env"),
                    client.get("/api/providers/oauth"),
                    client.get("/api/model/info"),
                    client.get("/api/model/moa"),
                    client.get("/api/skills"),
                ),
                timeout=3.0,
            )
    finally:
        release.set()
        holder.join(timeout=5.0)

    assert [r.status_code for r in responses] == [200, 200, 200, 200, 200, 200]


# ---------------------------------------------------------------------------
# 2. Passive get_qwen_auth_status() makes zero network calls
# ---------------------------------------------------------------------------


def test_get_qwen_auth_status_expired_token_makes_zero_network_calls(tmp_path, monkeypatch):
    """Expired local Qwen credentials must never trigger an HTTP refresh during status inspection."""
    from hermes_cli.auth import get_qwen_auth_status

    creds_path = tmp_path / ".qwen" / "oauth_creds.json"
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    expired_ms = int((time.time() - 3600) * 1000)
    creds_path.write_text(
        json.dumps(
            {
                "access_token": "expired-token",
                "refresh_token": "stale-refresh-token",
                "token_type": "Bearer",
                "expiry_date": expired_ms,
                "resource_url": "portal.qwen.ai",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("hermes_cli.auth._qwen_cli_auth_path", lambda: creds_path)

    with patch("hermes_cli.auth_qwen.httpx.post") as mock_post, patch(
        "hermes_cli.auth._refresh_qwen_cli_tokens"
    ) as mock_refresh:
        status = get_qwen_auth_status()

    mock_post.assert_not_called()
    mock_refresh.assert_not_called()
    assert status["logged_in"] is False
    assert status.get("expired") is True
    assert "Alibaba Cloud (Token Plan)" in (status.get("error") or "")


# ---------------------------------------------------------------------------
# 3. Multi-profile OAuth cache isolation + file-mtime invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_cache_isolates_profiles_and_invalidates_on_auth_file_change(
    tmp_path, monkeypatch
):
    """OAuth status cache keys on (hermes_home_key(), auth_files_mtime_stamp)."""
    from hermes_cli import web_server
    import hermes_cli.web_routers.oauth as oauth_router
    from hermes_constants import get_hermes_home, hermes_home_key

    default_home = tmp_path / ".hermes"
    alpha_home = default_home / "profiles" / "alpha"
    default_home.mkdir(parents=True, exist_ok=True)
    alpha_home.mkdir(parents=True, exist_ok=True)
    (default_home / "config.yaml").write_text("model:\n  default: test\n", encoding="utf-8")
    (alpha_home / "config.yaml").write_text("model:\n  default: test\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    oauth_router._invalidate_oauth_status_cache()

    # Cache keys must incorporate resolved hermes_home_key() and keep profiles distinct.
    key_default = oauth_router._oauth_cache_key(None)
    key_alpha = oauth_router._oauth_cache_key("alpha")
    assert isinstance(key_default, tuple) and key_default[0] == hermes_home_key(default_home)
    assert isinstance(key_alpha, tuple) and key_alpha[0] == hermes_home_key(alpha_home)
    assert key_default != key_alpha

    # Writing .anthropic_oauth.json must immediately change the cache key.
    (default_home / ".anthropic_oauth.json").write_text('{"v": 1}', encoding="utf-8")
    assert oauth_router._oauth_cache_key(None) != key_default

    # Now exercise GET /api/providers/oauth across both profiles and verify auth.json invalidation.
    probe_calls: list[str] = []

    def _fake_catalog():
        return [
            {
                "id": "demo",
                "name": "Demo",
                "flow": "external",
                "cli_command": "hermes auth add demo",
                "docs_url": "",
                "status_fn": None,
                "card_extras": {},
            }
        ]

    def _fake_statuses(_catalog):
        home = get_hermes_home()
        probe_calls.append(hermes_home_key(home))
        auth_file = home / "auth.json"
        tag = auth_file.read_text(encoding="utf-8") if auth_file.exists() else "empty"
        return [{"logged_in": auth_file.exists(), "source_label": f"{home.name}:{tag}"}]

    monkeypatch.setattr(oauth_router, "_build_oauth_catalog", _fake_catalog)
    monkeypatch.setattr(oauth_router, "_resolve_provider_statuses", _fake_statuses)
    oauth_router._invalidate_oauth_status_cache()

    transport = httpx.ASGITransport(app=web_server.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers=_authed_headers()
    ) as client:
        r_def_1 = await client.get("/api/providers/oauth")
        r_alp_1 = await client.get("/api/providers/oauth", params={"profile": "alpha"})
        # Second calls hit cache without re-probing.
        r_def_2 = await client.get("/api/providers/oauth")
        r_alp_2 = await client.get("/api/providers/oauth", params={"profile": "alpha"})

        assert r_def_1.json()["providers"][0]["status"]["source_label"] == ".hermes:empty"
        assert r_alp_1.json()["providers"][0]["status"]["source_label"] == "alpha:empty"
        assert r_def_2.json() == r_def_1.json()
        assert r_alp_2.json() == r_alp_1.json()
        assert len(probe_calls) == 2

        # External CLI login writes auth.json in alpha -> immediate cache miss for alpha only.
        (alpha_home / "auth.json").write_text('{"active_provider": "demo"}', encoding="utf-8")
        r_alp_3 = await client.get("/api/providers/oauth", params={"profile": "alpha"})
        r_def_3 = await client.get("/api/providers/oauth")

    assert r_alp_3.json()["providers"][0]["status"]["logged_in"] is True
    assert "active_provider" in r_alp_3.json()["providers"][0]["status"]["source_label"]
    assert r_def_3.json()["providers"][0]["status"]["logged_in"] is False
    assert len(probe_calls) == 3


# ---------------------------------------------------------------------------
# 4. Boot prewarm + manifest-only memoized _channel_managed_env_keys()
# ---------------------------------------------------------------------------


def test_warm_platform_registry_runs_refresh_entries_and_providers(monkeypatch):
    """Startup prewarm must discover plugins before resolving entries and warm providers."""
    import gateway.platform_registry as reg_mod
    import hermes_cli.catalog_platform_listing as listing_mod
    from hermes_cli import web_server_app
    import providers as providers_mod

    order: list[str] = []

    monkeypatch.setattr(listing_mod, "refresh_platform_plugins", lambda: order.append("refresh"))

    class _FakeRegistry:
        def plugin_entries(self):
            order.append("entries")
            return []

    monkeypatch.setattr(reg_mod, "platform_registry", _FakeRegistry())
    monkeypatch.setattr(providers_mod, "list_providers", lambda: order.append("providers") or [])

    web_server_app._warm_platform_registry()
    assert order == ["refresh", "entries", "providers"]


def test_channel_managed_env_keys_is_manifest_only_memoized_and_reactive(tmp_path, monkeypatch):
    """_channel_managed_env_keys() never imports adapters, memoizes per profile+stamp,
    and invalidates when a user platform plugin manifest is added."""
    import hermes_cli.catalog_platform_listing as listing_mod
    import hermes_cli.web_server_messaging as messaging_mod

    home = tmp_path / ".hermes"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))

    # Must NEVER trigger full catalog / plugin discovery / adapter module imports.
    def _forbidden(*_a, **_kw):
        raise AssertionError("adapter discovery/import must not run in _channel_managed_env_keys")

    monkeypatch.setattr(messaging_mod, "_messaging_platform_catalog", _forbidden)
    monkeypatch.setattr(listing_mod, "refresh_platform_plugins", _forbidden)

    # Ensure heavy adapter packages are not pulled in by this call.
    had_discord = "discord" in sys.modules

    keys_first = messaging_mod._channel_managed_env_keys()
    assert isinstance(keys_first, frozenset)
    assert "DISCORD_BOT_TOKEN" in keys_first
    assert "TELEGRAM_BOT_TOKEN" in keys_first
    assert "WHATSAPP_MODE" in keys_first
    assert "WHATSAPP_DM_POLICY" in keys_first
    # Setup-hidden knobs must remain visible on the Keys page (not channel-managed).
    assert "DISCORD_HOME_CHANNEL" not in keys_first
    assert "DISCORD_ALLOW_ALL_USERS" not in keys_first
    if not had_discord:
        assert "discord" not in sys.modules

    # Memoization check: second call with unchanged manifests must not re-parse manifests.
    read_count = {"n": 0}
    real_manifests = messaging_mod._platform_plugin_manifests

    def _counting_manifests(*args, **kwargs):
        read_count["n"] += 1
        return real_manifests(*args, **kwargs)

    monkeypatch.setattr(messaging_mod, "_platform_plugin_manifests", _counting_manifests)
    keys_second = messaging_mod._channel_managed_env_keys()
    assert keys_second == keys_first
    assert read_count["n"] == 0, "expected memoized hit without re-reading manifests"

    # Adding a user platform plugin manifest must immediately invalidate the cache.
    custom_dir = home / "plugins" / "platforms" / "acmechat"
    custom_dir.mkdir(parents=True, exist_ok=True)
    (custom_dir / "plugin.yaml").write_text(
        "name: acmechat\n"
        "kind: platform\n"
        "requires_env:\n"
        "  - name: ACMECHAT_BOT_TOKEN\n"
        "    password: true\n",
        encoding="utf-8",
    )
    keys_after = messaging_mod._channel_managed_env_keys()
    assert "ACMECHAT_BOT_TOKEN" in keys_after
    assert read_count["n"] >= 1


# ---------------------------------------------------------------------------
# 5. Non-blocking model options (zero blocking models.dev / model_catalog network)
# ---------------------------------------------------------------------------


def test_build_model_options_non_blocking_never_blocks_on_models_dev_or_catalog(
    tmp_path, monkeypatch
):
    """Normal build_model_options_payload (refresh=False) must pass allow_network=False
    to fetch_models_dev and cache_only=True to model_catalog.get_catalog."""
    import agent.models_dev as models_dev_mod
    import hermes_cli.model_catalog as catalog_mod
    from hermes_cli.inventory import build_model_options_payload, load_picker_context

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    catalog_mod.reset_cache()

    models_dev_calls: list[bool] = []

    def _guarded_fetch_models_dev(force_refresh: bool = False, *, allow_network: bool = True):
        models_dev_calls.append(allow_network)
        if allow_network:
            raise AssertionError("fetch_models_dev was called with allow_network=True on non-blocking path")
        return {}

    swr_urls: list[str] = []

    def _forbidden_sync_fetch(*_args, **_kwargs):
        raise AssertionError("model_catalog performed synchronous network fetch on non-blocking path")

    monkeypatch.setattr(models_dev_mod, "fetch_models_dev", _guarded_fetch_models_dev)
    monkeypatch.setattr(catalog_mod, "_seed_cache_from_bundled", lambda: False)
    monkeypatch.setattr(catalog_mod, "_fetch_manifest_with_fallback", _forbidden_sync_fetch)
    monkeypatch.setattr(catalog_mod, "_fetch_manifest", _forbidden_sync_fetch)
    monkeypatch.setattr(catalog_mod, "_spawn_catalog_swr_refresh", lambda url: swr_urls.append(url))

    # Direct cache_only=True contract on model_catalog.get_catalog:
    assert catalog_mod.get_catalog(cache_only=True) == {}
    assert len(swr_urls) == 1

    # End-to-end build_model_options_payload (refresh=False):
    swr_urls.clear()
    payload = build_model_options_payload(load_picker_context(), refresh=False)
    assert isinstance(payload, dict) and "providers" in payload
    assert models_dev_calls, "expected fetch_models_dev to be called"
    assert all(allowed is False for allowed in models_dev_calls)
    assert len(swr_urls) >= 1, "expected background SWR warm on cold catalog miss"
