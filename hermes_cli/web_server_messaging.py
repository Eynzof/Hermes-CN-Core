"""Messaging-platform catalog and onboarding helpers: platform overrides/env discovery, WhatsApp
and Telegram onboarding state.
"""

import logging
import os
import subprocess
import threading
from dataclasses import dataclass
from fastapi import HTTPException
from pathlib import Path
from typing import Any, Optional
from hermes_cli.config_provider_env import core_declared_env_names
from hermes_cli.config import (
    OPTIONAL_ENV_VARS, _STATIC_CORE_ENV_NAMES, _manifest_env_info,
    _platform_manifest_env_entries, _platform_plugin_manifests, get_project_root,
    platform_manifest_stamp, write_platform_config_field,
)
from hermes_cli.setup_hidden_env import is_setup_hidden_env as _is_setup_hidden_env
from hermes_cli.version_info import hermes_user_agent

# Same logger the code used before extraction (record parity).
_log = logging.getLogger("hermes_cli.web_server")


# Card metadata for core-only platforms (no plugin, so no PlatformEntry to declare it). Plugin
# platforms declare theirs on their PlatformEntry (``dashboard_*`` / ``docs_url``, see
# :func:`_plugin_card_fields`). Entries omit fields they don't need; the catalog builder fills in
# env_vars from OPTIONAL_ENV_VARS via prefix matching when not specified.
_PLATFORM_OVERRIDES: dict[str, dict[str, Any]] = {
    "api_server": {
        "name": "API server",
        "description": "Expose Hermes as an OpenAI-compatible HTTP API for tools like Open WebUI.",
        "docs_url": "https://hermes-agent.nousresearch.com/docs/user-guide/messaging/",
        "env_vars": (
            "API_SERVER_ENABLED", "API_SERVER_KEY", "API_SERVER_PORT", "API_SERVER_HOST",
            "API_SERVER_MODEL_NAME",
        ),
        "required_env": (),
    },
    "webhook": {
        "name": "Webhooks",
        "description": "Receive events from GitHub, GitLab, and other webhook sources.",
        "docs_url": "https://hermes-agent.nousresearch.com/docs/user-guide/messaging/webhooks/",
        "env_vars": ("WEBHOOK_ENABLED", "WEBHOOK_PORT", "WEBHOOK_SECRET"), "required_env": (),
    },
    "msgraph_webhook": {
        "name": "Microsoft Graph Webhook",
        "description": "Receive Microsoft Graph change notifications (Teams meetings, Outlook, …).",
        "docs_url": "https://hermes-agent.nousresearch.com/docs/user-guide/messaging/msgraph-webhook",
        "required_env": (),
    },
    "relay": {
        "name": "Relay (experimental)",
        "description": "Generic relay adapter fronted by the Hermes Relay connector.",
        "docs_url": "", "required_env": (),
    },
}

# Display order: well-known platforms surface first; unknown plugins fall to
# the end alphabetically.
_PLATFORM_ORDER: tuple[str, ...] = (
    "telegram", "discord", "slack", "mattermost", "matrix", "whatsapp", "signal", "bluebubbles",
    "email", "sms", "google_chat",
    "api_server", "webhook",
)


def _card_env_table() -> dict[str, dict[str, Any]]:
    """Env-var metadata for the bound home's cards: its own user platform plugin manifests read now,
    under the bundled platform plugin manifests and core declarations (a user manifest cannot unmask
    a bundled or core secret). ``OPTIONAL_ENV_VARS``'s other entries came from the LAUNCH home's
    user plugins at import, so they are left out: another profile may carry a different version of
    that plugin."""
    core_names = core_declared_env_names()
    core = {k: v for k, v in OPTIONAL_ENV_VARS.items() if k in core_names}
    bundled = _manifest_env_info(_platform_plugin_manifests(source="bundled"))
    return {**_manifest_env_info(_platform_plugin_manifests(source="user")), **bundled, **core}


def _messaging_platform_catalog() -> tuple[dict[str, Any], ...]:
    """Build the messaging catalog from the gateway's Platform enum + plugin registry.

    Built-ins come from ``gateway.config.Platform`` (LOCAL excluded); plugin platforms from
    ``platform_registry.plugin_entries()`` so new adapters appear without a code change here.
    UI metadata comes from each plugin's PlatformEntry, or :data:`_PLATFORM_OVERRIDES` for core-only
    platforms; the rest is derived from id/required_env.
    """
    from gateway.config import Platform

    # Resolve plugin entries FIRST: plugin platforms leak into ``Platform.__members__`` as
    # pseudo-members once anything calls ``Platform("<plugin id>")``, and iterating the enum
    # first would claim them with no plugin metadata (nameless "Irc"/"Ntfy" cards).
    plugin_map: dict[str, Any] = {}
    try:
        # This server process does not import model_tools (whose import discovers plugins), and it
        # outlives installs made elsewhere (the gateway's background default install, another
        # terminal): refresh against the plugin tree on every read, not once per process.
        from hermes_cli.catalog_platform_listing import refresh_platform_plugins
        refresh_platform_plugins()
        from gateway.platform_registry import platform_registry
        for plugin_entry in platform_registry.plugin_entries():
            plugin_map[plugin_entry.name] = plugin_entry
    except Exception:
        _log.debug("plugin platform registry unavailable", exc_info=True)

    # A plugin installed after this process imported config (Desktop/dashboard install, the
    # background default install, another profile's) is described from its manifest, read now.
    env_table = _card_env_table()
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    builtin = [m.value for m in Platform.__members__.values() if m.value != "local"]
    for pid in builtin + list(plugin_map):
        if pid in seen:
            continue
        seen.add(pid)
        entries.append(_build_catalog_entry(pid, plugin_map.get(pid), env_table))

    order = {pid: idx for idx, pid in enumerate(_PLATFORM_ORDER)}
    entries.sort(key=lambda e: (order.get(e["id"], len(_PLATFORM_ORDER)), e["name"].lower()))
    return tuple(entries)


# Core-managed WhatsApp bridge knobs rendered on the WhatsApp onboarding card
# (web_routers/messaging.py) even though whatsapp/plugin.yaml does not list them.
_EXTRA_CHANNEL_MANAGED_ENV_KEYS = frozenset({"WHATSAPP_MODE", "WHATSAPP_DM_POLICY"})
_CHANNEL_ENV_KEYS_CACHE: dict[str, tuple[tuple[Any, ...], frozenset[str]]] = {}
_BUNDLED_MANIFESTS_CACHE: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {}
_CHANNEL_ENV_KEYS_LOCK = threading.Lock()


def _bundled_platform_plugins_root() -> str:
    return str(Path(os.getenv("HERMES_BUNDLED_PLUGINS") or get_project_root() / "plugins") / "platforms")


def _bundled_platform_manifests_cached(root_key: str) -> tuple[tuple[str, dict[str, Any]], ...]:
    with _CHANNEL_ENV_KEYS_LOCK:
        cached = _BUNDLED_MANIFESTS_CACHE.get(root_key)
    if cached is not None:
        return cached
    loaded = tuple(_platform_plugin_manifests(source="bundled"))
    with _CHANNEL_ENV_KEYS_LOCK:
        _BUNDLED_MANIFESTS_CACHE[root_key] = loaded
    return loaded


def _manifest_platform_ids(dir_name: str, manifest: dict[str, Any]) -> tuple[str, ...]:
    """Candidate platform ids derived purely from a plugin manifest (no adapter import)."""
    ids: list[str] = []
    for raw in (dir_name, manifest.get("platform"), manifest.get("name")):
        slug = str(raw or "").strip().lower()
        if not slug:
            continue
        ids.append(slug)
        if slug.endswith("-platform"):
            ids.append(slug[: -len("-platform")])
    return tuple(dict.fromkeys(ids))


def _compute_channel_managed_env_keys(bundled_root: str) -> frozenset[str]:
    """Build the channel-managed env key set strictly from static declarations + platform plugin
    manifests, without running plugin discovery or importing Python adapter modules."""
    from gateway.config import Platform

    core = {k: v for k, v in OPTIONAL_ENV_VARS.items() if k in _STATIC_CORE_ENV_NAMES}
    bundled_manifests = _bundled_platform_manifests_cached(bundled_root)
    user_manifests = tuple(_platform_plugin_manifests(source="user"))
    env_table = {**_manifest_env_info(user_manifests), **_manifest_env_info(bundled_manifests), **core}

    pids: set[str] = {m.value for m in Platform.__members__.values() if m.value != "local"} | set(_PLATFORM_OVERRIDES)
    keys: set[str] = set(_EXTRA_CHANNEL_MANAGED_ENV_KEYS)
    for dir_name, manifest in (*bundled_manifests, *user_manifests):
        pids.update(_manifest_platform_ids(dir_name, manifest))
        for env_name, _is_sec, _meta in _platform_manifest_env_entries(manifest, optional=False):
            keys.add(env_name)
    for pid in pids:
        override = _PLATFORM_OVERRIDES.get(pid) or {}
        if "env_vars" in override:
            keys.update(k for k in override["env_vars"] if not _is_setup_hidden_env(k))
        keys.update(_discover_platform_env_vars(pid, env_table))
    return frozenset(keys)


def _channel_managed_env_keys() -> frozenset[str]:
    """Env-var keys owned by a Channels page platform card; the Keys/Env page hides them so the
    same fields aren't duplicated. Manifest-only and memoized per ``(hermes_home_key(),
    manifest_stamp)`` so cold ``GET /api/env`` runs in milliseconds without importing heavy
    adapter modules (discord.py, etc.). Best-effort: returns empty frozenset on failure."""
    try:
        from hermes_constants import hermes_home_key

        home_key = hermes_home_key()
        bundled_root = _bundled_platform_plugins_root()
        stamp = (platform_manifest_stamp(), bundled_root)
        with _CHANNEL_ENV_KEYS_LOCK:
            cached = _CHANNEL_ENV_KEYS_CACHE.get(home_key)
            if cached is not None and cached[0] == stamp:
                return cached[1]
        keys = _compute_channel_managed_env_keys(bundled_root)
        with _CHANNEL_ENV_KEYS_LOCK:
            _CHANNEL_ENV_KEYS_CACHE[home_key] = (stamp, keys)
        return keys
    except Exception:
        _log.debug("could not build channel-managed env key set", exc_info=True)
        return frozenset()


# Cross-cutting gateway / relay knobs stay on the Keys → Settings tab even though
# they use the ``messaging`` category in OPTIONAL_ENV_VARS. Platform-scoped vars
# (``DISCORD_*``, ``MATRIX_*``, …) are owned by the Messaging UI instead.
_MESSAGING_KEYS_PAGE_KEYS = frozenset({
    "GATEWAY_ALLOW_ALL_USERS", "GATEWAY_PROXY_KEY", "GATEWAY_PROXY_URL"})


def _platform_env_prefixes(platform_id: str) -> tuple[str, ...]:
    """Env-var prefixes owned by a messaging platform card (shared with the profile-clone
    channel stripper so a card and a clone agree on which keys belong to a platform)."""
    from hermes_cli.profile_channels import platform_env_prefixes
    return platform_env_prefixes(platform_id)


def _discover_platform_env_vars(platform_id: str, env_table: dict[str, dict[str, Any]]) -> tuple[str, ...]:
    """All messaging-category env vars for a platform (override + plugin + prefix)."""
    prefixes = _platform_env_prefixes(platform_id)
    return tuple(sorted({
        name for name, info in env_table.items()
        if info.get("category") == "messaging"
        and name not in _MESSAGING_KEYS_PAGE_KEYS
        and not _is_setup_hidden_env(name)
        and any(name.startswith(prefix) for prefix in prefixes)}))


def _merge_platform_env_vars(platform_id: str, override: dict[str, Any], plugin_entry: Any | None,
                             env_table: dict[str, dict[str, Any]]) -> tuple[str, ...]:
    """Canonical env-var list for a platform card. Required credentials always survive: hiding a
    required field would make the platform unconfigurable."""
    discovered = _discover_platform_env_vars(platform_id, env_table)
    if "env_vars" in override:
        explicit = tuple(key for key in override["env_vars"] if not _is_setup_hidden_env(key))
        return tuple(dict.fromkeys((*explicit, *discovered)))
    if plugin_entry is not None and plugin_entry.required_env:
        return tuple(dict.fromkeys((*tuple(plugin_entry.required_env), *discovered)))
    return discovered


def _plugin_card_fields(plugin_entry: Any) -> dict[str, Any]:
    """A plugin's declared card metadata in override shape; undeclared fields are left out so
    the builder falls back exactly as for a platform with no metadata."""
    fields: dict[str, Any] = {
        "name": plugin_entry.dashboard_label, "description": plugin_entry.dashboard_description,
        "docs_url": plugin_entry.docs_url,
    }
    if plugin_entry.dashboard_env_vars:
        fields["env_vars"] = plugin_entry.dashboard_env_vars
    if plugin_entry.dashboard_required_env is not None:
        fields["required_env"] = plugin_entry.dashboard_required_env
    return fields


def _build_catalog_entry(platform_id: str, plugin_entry: Any | None = None,
                         env_table: dict[str, dict[str, Any]] = OPTIONAL_ENV_VARS) -> dict[str, Any]:
    """One card. ``env_info`` carries each field's declaration from ``env_table`` (labels, secrecy)."""
    override = _PLATFORM_OVERRIDES.get(platform_id) or (
        _plugin_card_fields(plugin_entry) if plugin_entry is not None else {})
    if "required_env" in override:
        required_env = tuple(override["required_env"])
    else:
        required_env = tuple(plugin_entry.required_env or ()) if plugin_entry is not None else ()
    plugin_label = plugin_entry.label if plugin_entry is not None else None
    plugin_hint = (plugin_entry.install_hint or "") if plugin_entry is not None else None
    env_vars = _merge_platform_env_vars(platform_id, override, plugin_entry, env_table)
    return {
        "id": platform_id,
        "name": override.get("name") or plugin_label or platform_id.replace("_", " ").title(),
        "description": override.get("description") or plugin_hint or "",
        "docs_url": override.get("docs_url", ""),
        "env_vars": env_vars,
        "env_info": {key: env_table[key] for key in env_vars if key in env_table},
        "required_env": required_env,
    }


def _write_platform_enabled(platform_id: str, enabled: bool) -> None:
    write_platform_config_field(platform_id, "enabled", enabled)


@dataclass
class _WhatsAppOnboardingSession:
    proc: subprocess.Popen | None
    mode: str
    allowed_users: str
    session_path: str
    expires_at: str
    expires_at_ts: float
    profile: str | None = None
    status: str = "starting"
    qr_payload: str | None = None
    account_id: str | None = None
    account_name: str | None = None
    account_phone: str | None = None
    error: str | None = None
    starting_process: bool = False
    session_reserved: bool = False
    expiry_timer: threading.Timer | None = None
    web_version: str = ""  # whatsapp.web_version, validated by the start route before the worker launches


_whatsapp_onboarding_sessions: dict[str, _WhatsAppOnboardingSession] = {}


def _whatsapp_session_path() -> Path:
    from hermes_constants import get_hermes_dir
    return get_hermes_dir("platforms/whatsapp/session", "whatsapp/session")


_WHATSAPP_PAYLOAD_FIELDS = (
    "status", "qr_payload", "expires_at", "mode", "allowed_users", "account_id", "account_name",
    "account_phone", "error",
)


def _whatsapp_onboarding_payload(pairing_id: str, record: _WhatsAppOnboardingSession) -> dict[str, Any]:
    return {"pairing_id": pairing_id, **{f: getattr(record, f) for f in _WHATSAPP_PAYLOAD_FIELDS}}


def _restart_gateway_after_whatsapp_onboarding(profile: Optional[str] = None) -> dict[str, Any]:
    from hermes_cli.web_server_gateway import _restart_gateway_after
    return _restart_gateway_after(profile, what="WhatsApp onboarding", label="WhatsApp onboarding")


_TELEGRAM_ONBOARDING_DEFAULT_URL = "https://setup.hermes-agent.nousresearch.com"


@dataclass
class _TelegramOnboardingPairing:
    poll_token: str
    expires_at: str
    expires_at_ts: float
    bot_token: str | None = None
    bot_username: str | None = None
    owner_user_id: str | None = None


_telegram_onboarding_pairings: dict[str, _TelegramOnboardingPairing] = {}
_telegram_onboarding_lock = threading.RLock()


def _telegram_onboarding_base_url() -> str:
    return os.getenv("TELEGRAM_ONBOARDING_URL", _TELEGRAM_ONBOARDING_DEFAULT_URL).strip().rstrip("/")


def _telegram_onboarding_error_message(error: str, fallback: str) -> str:
    return {
        "not_found": "Telegram pairing was not found. Start a new setup.",
        "expired": "Telegram setup expired. Start a new setup.",
        "claimed": "Telegram setup was already claimed. Start a new setup.",
        "unauthorized": "Telegram setup service rejected this request.",
        "telegram_manager_bot_token_not_configured": "Telegram setup service is not configured.",
        "telegram_token_fetch_failed": "Telegram could not finish bot setup. Try again.",
    }.get(error, fallback)


_TELEGRAM_UNAVAILABLE = "Telegram setup service is unavailable. Try again shortly."
_TELEGRAM_INVALID = "Telegram setup service returned an invalid response."


def _telegram_onboarding_request_sync(
    method: str, path: str, *, body: dict[str, Any] | None = None, bearer_token: str | None = None
) -> dict[str, Any]:
    import httpx
    headers = {"Accept": "application/json", "User-Agent": hermes_user_agent("HermesDashboard")}
    request_kwargs: dict[str, Any] = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        request_kwargs["json"] = body
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    try:
        with httpx.Client(timeout=httpx.Timeout(10.0)) as client:
            response = client.request(method, f"{_telegram_onboarding_base_url()}{path}", headers=headers, **request_kwargs)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        try:
            parsed = exc.response.json()
        except Exception:
            parsed = {}
        error = str(parsed.get("error") or parsed.get("status") or "")
        detail = _telegram_onboarding_error_message(error, "Telegram setup service returned an error.")
        if error in {"expired", "claimed"}:
            status_code = 410
        else:
            status_code = 404 if exc.response.status_code == 404 else 502
        raise HTTPException(status_code=status_code, detail=detail) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=_TELEGRAM_UNAVAILABLE) from exc

    try:
        parsed = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=_TELEGRAM_INVALID) from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=502, detail=_TELEGRAM_INVALID)
    return parsed
