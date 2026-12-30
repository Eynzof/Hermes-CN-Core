"""Remote model catalog fetcher.

``get_catalog()`` returns the parsed manifest: in-process cache (TTL) → disk cache at
``~/.hermes/cache/model_catalog.json`` → master URL fetch; any fetch failure keeps the stale copy
(or ``{}``, and the URL is not retried for ``FETCH_RETRY_DELAY_SECONDS``). ``get_curated_openrouter_models()`` / ``get_curated_nous_models()`` are thin accessors
whose callers fall back to the in-repo lists on ``None``.

CN fork: the master URL is the Hermes CN Desktop mirror, and a bundled
``model-catalog.json`` (source checkout / frozen runtime) seeds a cold cache.
"""
from __future__ import annotations

import contextvars
import ipaddress
import json
import logging
import os
import re
import sys
import sysconfig
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hermes_cli.version_info import hermes_user_agent
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# CN fork: the Hermes CN Desktop site hosts the primary manifest mirror.
DEFAULT_CATALOG_URL = "https://desktop.hermesagent.org.cn/api/model-catalog.json"
# The raw GitHub copies are the same manifest and are not bot-gated; they are used by
# the background SWR refresh fallback chain. Order matters: the manifest lives in the
# docs app's public tree, so its raw path is preferred; the legacy website/static path
# stays second. scripts/build_model_catalog.py keeps the two byte-identical.
DEFAULT_CATALOG_FALLBACK_URLS: tuple[str, ...] = (
    "https://raw.githubusercontent.com/NousResearch/hermes-agent/main/apps/docs/public/api/model-catalog.json",
    "https://raw.githubusercontent.com/NousResearch/hermes-agent/main/website/static/api/model-catalog.json",
)
DEFAULT_TTL_MINUTES = 20
# Legacy key, honoured only when the user set it explicitly; ``ttl_minutes`` is the shipped default.
DEFAULT_TTL_HOURS = DEFAULT_TTL_MINUTES / 60.0
DEFAULT_FETCH_TIMEOUT = 8.0
# After a failed fetch with no cached manifest to serve, the same URL is not retried in this process
# for this long: an offline user would otherwise wait out the timeout (primary + fallback URL, ~16 s)
# on every picker build. Same window as the models.dev registry's failure backoff.
FETCH_RETRY_DELAY_SECONDS = 300.0
SUPPORTED_SCHEMA_VERSION = 1

# In-process cache, invalidated against the disk file's path + mtime and TTL. The path matters:
# under a multiplexed gateway each profile has its own ``<home>/cache/model_catalog.json``, and
# mtime alone cannot tell two profiles' files apart.
_catalog_cache: dict[str, Any] | None = None
_catalog_cache_source_mtime: float = 0.0
_catalog_cache_source_path: str = ""
# ``monotonic()`` deadline before which a failed fetch is not retried (see FETCH_RETRY_DELAY_SECONDS),
# keyed by (profile home key, "manifest" | "override", URL): one gateway process serves many profiles,
# and a dead override must not skip the manifest's fallback chain when both share a URL. Pickers and
# the gateway's refresh thread touch it concurrently, hence the lock.
_fetch_retry_after: dict[tuple[str, str, str], float] = {}
_fetch_retry_lock = threading.Lock()


def _backoff_key(kind: str, url: str) -> tuple[str, str, str]:
    from hermes_constants import hermes_home_key
    return (hermes_home_key(), kind, url)


def _backing_off(kind: str, url: str) -> bool:
    key = _backoff_key(kind, url)
    with _fetch_retry_lock:
        return time.monotonic() < _fetch_retry_after.get(key, 0.0)


def _note_fetch_result(kind: str, url: str, ok: bool) -> None:
    key = _backoff_key(kind, url)
    with _fetch_retry_lock:
        if ok:
            _fetch_retry_after.pop(key, None)
        else:
            _fetch_retry_after[key] = time.monotonic() + FETCH_RETRY_DELAY_SECONDS


def clear_fetch_backoff() -> None:
    """Forget the active profile's fetch failures so an explicit refresh retries every URL."""
    from hermes_constants import hermes_home_key
    home = hermes_home_key()
    with _fetch_retry_lock:
        for key in [k for k in _fetch_retry_after if k[0] == home]:
            del _fetch_retry_after[key]


def _valid_catalog_override(url: str) -> bool:
    """Validate before urlsplit can discard controls. Never resolve DNS on a picker read."""
    if not url or re.search(r"[\s\\\x00-\x1f\x7f-\x9f]|%(?![0-9a-fA-F]{2})", url):
        return False
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.port == 0 or parsed.netloc.endswith(":")):
            return False
        host = parsed.hostname.removesuffix(".").encode("idna").decode("ascii")
    except ValueError:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        return (len(host) <= 253 and len(labels) > 1
                and labels[-1] not in {"localhost", "local", "internal", "lan", "home", "localdomain"}
                and not re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", labels[-1])
                and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                        for label in labels))
    return address.is_global and not address.is_multicast and "%" not in host


def _load_catalog_config() -> dict[str, Any]:
    """Load the ``model_catalog`` config block with defaults filled in."""
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
    except Exception:
        cfg = {}
    raw = cfg.get("model_catalog")
    if not isinstance(raw, dict):
        raw = {}

    # ``ttl_hours`` (legacy) is honoured only when ``ttl_minutes`` is still at its default —
    # load_config() deep-merges the default in, so "present" alone doesn't mean "user-set".
    ttl_minutes = raw.get("ttl_minutes")
    try:
        ttl_minutes = float(ttl_minutes) if ttl_minutes not in (None, "") else DEFAULT_TTL_MINUTES
    except (TypeError, ValueError):
        ttl_minutes = DEFAULT_TTL_MINUTES
    if ttl_minutes == DEFAULT_TTL_MINUTES and raw.get("ttl_hours"):
        try:
            ttl_minutes = float(raw["ttl_hours"]) * 60.0
        except (TypeError, ValueError):
            pass
    if ttl_minutes <= 0:
        ttl_minutes = DEFAULT_TTL_MINUTES

    url = str(raw.get("url") or DEFAULT_CATALOG_URL)
    # health: allow HX002 -- Desktop launch bridge for the default mirror only. Explicit YAML always wins.
    override = os.environ.get("HERMES_MODEL_CATALOG_URL", "")
    fallbacks = ()
    if url == DEFAULT_CATALOG_URL and _valid_catalog_override(override):
        url = override
        fallbacks = tuple(dict.fromkeys((url, DEFAULT_CATALOG_URL, *DEFAULT_CATALOG_FALLBACK_URLS)))[1:]

    return {
        "enabled": bool(raw.get("enabled", True)),
        "url": url,
        "fallback_urls": fallbacks,
        "ttl_hours": ttl_minutes / 60.0,
        "providers": raw.get("providers") if isinstance(raw.get("providers"), dict) else {}}


def _cache_path() -> Path:
    """Disk cache path; imported lazily so tests can monkeypatch home."""
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "cache" / "model_catalog.json"


def _fetch_manifest(url: str, timeout: float) -> dict[str, Any] | None:
    """HTTP GET the manifest URL and return a validated dict, or None on failure."""
    proxy_env = any(os.environ.get(name) for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"))

    def _do_fetch(use_proxy: bool = True) -> Any:
        # CN fork: retry without the proxy when the configured proxy refuses the connection.
        if use_proxy:
            opener = urllib.request.build_opener()
        else:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": hermes_user_agent()})
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())

    try:
        data = _do_fetch(use_proxy=True)
    except urllib.error.URLError as exc:
        reason = getattr(exc.reason, "winerror", None) or getattr(exc.reason, "errno", None)
        if proxy_env and reason in (10061, 111, 61):  # ECONNREFUSED on Windows/Linux/macOS
            logger.warning(
                "model catalog fetch failed because the configured proxy refused the connection; "
                "trying a direct fetch. If the direct fetch succeeds, consider unsetting "
                "HTTP_PROXY/HTTPS_PROXY or checking the proxy.",
            )
            try:
                data = _do_fetch(use_proxy=False)
            except Exception as direct_exc:  # pragma: no cover — defensive
                logger.info("model catalog direct fetch also failed (%s): %s", url, direct_exc)
                return None
        else:
            logger.info("model catalog fetch failed (%s): %s", url, exc)
            return None
    except (TimeoutError, json.JSONDecodeError, OSError) as exc:
        logger.info("model catalog fetch failed (%s): %s", url, exc)
        return None
    except Exception as exc:  # pragma: no cover — defensive
        logger.info("model catalog fetch errored (%s): %s", url, exc)
        return None
    if not _validate_manifest(data):
        logger.info("model catalog at %s failed schema validation", url)
        return None
    return data


def _fetch_manifest_with_fallback(
    primary_url: str, timeout: float, fallback_urls: tuple[str, ...] = DEFAULT_CATALOG_FALLBACK_URLS
) -> dict[str, Any] | None:
    """First manifest that fetches and validates from ``primary_url`` then ``fallback_urls`` (skipping
    any equal to the primary so a raw-GitHub-configured operator doesn't double-fetch), or None."""
    data = _fetch_manifest(primary_url, timeout)
    if data is not None:
        return data
    for url in fallback_urls:
        if not url or url == primary_url:
            continue
        data = _fetch_manifest(url, timeout)
        if data is not None:
            logger.info("model catalog primary URL failed; using fallback %s", url)
            return data
    return None


def _validate_manifest(data: Any) -> bool:
    """Return True when ``data`` matches the minimum manifest shape."""
    if not isinstance(data, dict):
        return False
    version = data.get("version")
    if not isinstance(version, int) or version > SUPPORTED_SCHEMA_VERSION:
        return False  # future schema we don't understand — refuse rather than guess
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return False
    for pname, pblock in providers.items():
        if not isinstance(pname, str) or not isinstance(pblock, dict):
            return False
        models = pblock.get("models")
        if not isinstance(models, list):
            return False
        if not all(isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip() for m in models):
            return False
    return True


def _read_disk_cache() -> tuple[dict[str, Any] | None, float]:
    """Return ``(data_or_none, mtime)``. mtime is 0 if file is missing."""
    path = _cache_path()
    try:
        mtime = path.stat().st_mtime
    except (OSError, FileNotFoundError):
        return (None, 0.0)
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return (None, 0.0)
    return (data, mtime) if _validate_manifest(data) else (None, 0.0)


def _write_disk_cache(data: dict[str, Any]) -> None:
    try:
        atomic_json_write(_cache_path(), data)
    except OSError as exc:
        logger.info("model catalog cache write failed: %s", exc)


def _bundled_catalog_candidates() -> list[Path]:
    """Return possible paths to a bundled model-catalog.json.

    Resolution mirrors hermes_constants._get_packaged_data_dir while also
    supporting a source checkout and PyInstaller-like frozen executables.
    """
    candidates: list[Path] = []
    rel = Path("website") / "static" / "api" / "model-catalog.json"

    # Source checkout / editable install
    from hermes_cli._startup_fast import project_root_str

    candidates.append(Path(project_root_str()) / rel)

    # setuptools data_files locations
    for scheme in ("data", "purelib", "platlib"):
        raw = sysconfig.get_path(scheme)
        if raw:
            candidates.append(Path(raw) / rel)

    # PyInstaller / frozen executable sibling
    exe_dir = Path(sys.executable).parent
    candidates.append(exe_dir / "model-catalog.json")
    candidates.append(exe_dir / "data" / "model-catalog.json")
    candidates.append(exe_dir / "_internal" / rel)

    # Desktop-managed runtime: catalog shipped next to HERMES_HOME
    try:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
        candidates.append(home.parent / "model-catalog.json")
        candidates.append(home.parent / "data" / "model-catalog.json")
    except Exception:
        pass

    return candidates


def _seed_cache_from_bundled() -> bool:
    """Seed the disk cache from a bundled catalog if one exists.

    Returns True when a valid bundled manifest was written to disk.
    """
    for src in _bundled_catalog_candidates():
        try:
            with open(src, encoding="utf-8-sig", errors="replace") as fh:
                data = json.loads(fh.read())
        except (OSError, json.JSONDecodeError):
            continue
        if not _validate_manifest(data):
            logger.debug("bundled model catalog at %s failed validation", src)
            continue
        _write_disk_cache(data)
        reset_cache()
        logger.info("seeded model catalog cache from bundled copy at %s", src)
        return True
    return False


# Stale-while-revalidate: at most one background manifest refresh in flight per cache file (i.e.
# per profile home — profile A's refresh must not suppress profile B's). The refreshed manifest
# lands on disk; the NEXT get_catalog() call picks it up via the mtime check.
_catalog_swr_lock = threading.Lock()
_catalog_swr_inflight: set[str] = set()


def _spawn_catalog_swr_refresh(url: str, *fallback_urls: str) -> None:
    """Refresh the catalog manifest off-thread (fire-and-forget, deduped per cache path)."""
    inflight_key = str(_cache_path())
    with _catalog_swr_lock:
        if inflight_key in _catalog_swr_inflight:
            return
        _catalog_swr_inflight.add(inflight_key)

    def _refresh() -> None:
        try:
            fetched = _fetch_manifest_with_fallback(
                url, DEFAULT_FETCH_TIMEOUT, fallback_urls or DEFAULT_CATALOG_FALLBACK_URLS)
            if fetched is not None:
                _write_disk_cache(fetched)
        except Exception:
            logger.debug("catalog SWR refresh failed", exc_info=True)
        finally:
            with _catalog_swr_lock:
                _catalog_swr_inflight.discard(inflight_key)

    # copy_context: the picker may be serving a profile scoped by the HERMES_HOME ContextVar
    # (tui_gateway ``_profile_scoped``), so the worker must write THAT profile's cache file.
    context = contextvars.copy_context()
    threading.Thread(target=lambda: context.run(_refresh), daemon=True, name="model-catalog-swr").start()


def _remember(data: dict[str, Any], mtime: float) -> dict[str, Any]:
    global _catalog_cache, _catalog_cache_source_mtime, _catalog_cache_source_path
    _catalog_cache, _catalog_cache_source_mtime = data, mtime
    _catalog_cache_source_path = str(_cache_path())
    return data


def _in_process_catalog() -> dict[str, Any] | None:
    """The in-process copy when it mirrors the ACTIVE profile's cache file, else None."""
    if _catalog_cache is not None and _catalog_cache_source_path == str(_cache_path()):
        return _catalog_cache
    return None


def get_catalog(*, force_refresh: bool = False, cache_only: bool = False) -> dict[str, Any]:
    """Parsed model catalog manifest, or ``{}`` on failure — never raises, so the CLI works offline
    (callers treat a missing provider/model as "use the in-repo fallback").

    When ``cache_only=True`` (non-blocking GUI read path), a cold cache never blocks on a remote
    HTTP fetch: it seeds from a bundled copy when available, warms the remote manifest in the
    background, and returns immediately."""
    cfg = _load_catalog_config()
    if not cfg["enabled"]:
        return {}
    ttl_seconds = max(0.0, cfg["ttl_hours"] * 3600.0)
    fallbacks = cfg.get("fallback_urls", ())
    disk_data, disk_mtime = _read_disk_cache()
    now = time.time()
    disk_fresh = disk_data is not None and (now - disk_mtime) < ttl_seconds

    if not force_refresh and disk_data is not None:
        cached = _in_process_catalog()
        if disk_fresh and cached is not None and disk_mtime == _catalog_cache_source_mtime:
            return cached
        if not disk_fresh:
            # Stale-while-revalidate: serve the expired disk copy now and refresh off-thread so the
            # /model picker (which calls this on every open) never blocks on the manifest fetch.
            # Only a cold cache (no disk copy at all) still blocks.
            _spawn_catalog_swr_refresh(cfg["url"], *fallbacks)
        return _remember(disk_data, disk_mtime)

    # CN fork: seed a cold cache from a bundled copy first so offline/fresh
    # installs (incl. the frozen Desktop runtime) still have a fallback.
    if disk_data is None and _seed_cache_from_bundled():
        disk_data, disk_mtime = _read_disk_cache()

    if cache_only and not force_refresh:
        if not _backing_off("manifest", cfg["url"]):
            _spawn_catalog_swr_refresh(cfg["url"], *fallbacks)
        if disk_data is not None:
            return _remember(disk_data, disk_mtime)
        return {}

    if not force_refresh and disk_data is None and _backing_off("manifest", cfg["url"]):
        return {}
    # Only a managed primary opts into synchronous failover. Existing user
    # URLs and the default still use the upstream mirrors solely on SWR.
    fetched = _fetch_manifest_with_fallback(cfg["url"], DEFAULT_FETCH_TIMEOUT, fallback_urls=fallbacks)
    _note_fetch_result("manifest", cfg["url"], fetched is not None)
    if fetched is not None:
        _write_disk_cache(fetched)
        new_disk_data, new_mtime = _read_disk_cache()
        if new_disk_data is not None:
            return _remember(new_disk_data, new_mtime)
        return _remember(fetched, now)
    if disk_data is not None:
        return _remember(disk_data, disk_mtime)
    return {}


def refresh_interval_seconds() -> float:
    """Return the configured catalog TTL in seconds (the gateway poll cadence)."""
    return max(60.0, _load_catalog_config()["ttl_hours"] * 3600.0)


def refresh_catalogs() -> bool:
    """Force-refresh every remote catalog the picker reads (manifest, OpenRouter live list, and the
    Nous Portal recommendations for a Nous account, the only reader), writing each disk cache so the
    next ``/model`` open in ANY process sees them. Blocking; run it off the event loop."""
    if not _load_catalog_config()["enabled"]:
        return False
    clear_fetch_backoff()  # provider overrides are re-asked too, not only the forced manifest
    catalog = get_catalog(force_refresh=True)
    try:
        from agent.secret_scope import get_secret
        from hermes_cli.anon_auth import current_nous_state, is_guest_state
        from hermes_cli.auth import read_credential_pool
        from hermes_cli.models import _resolve_nous_portal_url, fetch_nous_recommended_models, fetch_openrouter_models

        fetch_openrouter_models(force_refresh=True)
        logins = [current_nous_state(), *read_credential_pool("nous")]
        if any(e and not is_guest_state(e) for e in logins) or get_secret("NOUS_API_KEY"):
            fetch_nous_recommended_models(_resolve_nous_portal_url(), force_refresh=True)
    except Exception:
        logger.debug("provider catalog refresh failed", exc_info=True)
    return bool(catalog)


def _fetch_provider_override(provider: str) -> dict[str, Any] | None:
    """If ``model_catalog.providers.<name>.url`` is set, fetch that instead."""
    cfg = _load_catalog_config()
    if not cfg["enabled"]:
        return None
    provider_cfg = cfg["providers"].get(provider)
    if not isinstance(provider_cfg, dict):
        return None
    override_url = provider_cfg.get("url")
    if not isinstance(override_url, str) or not override_url.strip():
        return None
    # Overrides are usually third-party self-hosted: skip the disk cache, re-request every call
    # (except during a failure backoff; the caller then falls back to the main manifest).
    override_url = override_url.strip()
    if _backing_off("override", override_url):
        return None
    data = _fetch_manifest(override_url, DEFAULT_FETCH_TIMEOUT)
    _note_fetch_result("override", override_url, data is not None)
    return data


def _block_of(manifest: dict[str, Any] | None, provider: str) -> dict[str, Any] | None:
    block = (manifest or {}).get("providers", {}).get(provider)
    return block if isinstance(block, dict) else None


def _get_provider_block(provider: str, *, cache_only: bool = False) -> dict[str, Any] | None:
    """Return the provider's manifest block, respecting per-provider overrides."""
    override = None if cache_only else _fetch_provider_override(provider)
    catalog = get_catalog(cache_only=True) if cache_only else get_catalog()
    return _block_of(override, provider) or _block_of(catalog, provider)


def _block_ids(block: dict[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
    """``(id, entry)`` for every model entry of ``block`` with a non-empty id."""
    models = (block or {}).get("models", [])
    return [(mid, m) for m in models if isinstance(m, dict) and (mid := str(m.get("id") or "").strip())]


def get_curated_openrouter_models(*, cache_only: bool = False) -> list[tuple[str, str]] | None:
    """OpenRouter's curated ``[(id, description), ...]`` from the manifest."""
    rows = _block_ids(_get_provider_block("openrouter", cache_only=cache_only))
    return [(mid, str(m.get("description") or "")) for mid, m in rows] or None


def get_curated_nous_models(*, cache_only: bool = False) -> list[str] | None:
    """Nous Portal's curated model ids from the manifest."""
    return [mid for mid, _ in _block_ids(_get_provider_block("nous", cache_only=cache_only))] or None


def _default_model_from_block(block: dict[str, Any] | None) -> str | None:
    """Id of the model entry labeled ``"default": true``, or None."""
    return next((mid for mid, m in _block_ids(block) if m.get("default")), None)


def get_default_model_from_cache(provider: str) -> str | None:
    """The manifest's labeled default for ``provider`` (the model Hermes silently lands on when the
    user never picked one) — in-process then disk cache only, never a fetch."""
    cached = _in_process_catalog()
    found = _default_model_from_block(_block_of(cached, provider)) if cached is not None else None
    if found:
        return found
    disk_data, _mtime = _read_disk_cache()
    return _default_model_from_block(_block_of(disk_data, provider)) if disk_data is not None else None


def seed_cache_from_checkout(project_root: Path | str) -> bool:
    """Overwrite the disk cache with the checkout's model-catalog manifest.

    After ``hermes update`` that file IS the newest catalog, so the picker stays current even
    when the remote fetch is bot-gated. The docs app's copy at
    ``apps/docs/public/api/model-catalog.json`` is preferred; the legacy copy at
    ``website/static/api/model-catalog.json`` (kept for the raw URL released clients fetch)
    still seeds pre-relocation checkouts. Validated, then written via the same atomic writer."""
    for rel in (
        ("apps", "docs", "public", "api", "model-catalog.json"),
        ("website", "static", "api", "model-catalog.json"),
    ):
        src = Path(project_root).joinpath(*rel)
        try:
            with open(src, encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("model catalog seed from checkout skipped (%s): %s", src, exc)
            continue
        if not _validate_manifest(data):
            logger.debug("model catalog seed from checkout skipped: invalid manifest at %s", src)
            continue
        _write_disk_cache(data)
        reset_cache()  # drop the in-process copy so the next read picks up the seed
        return True
    return False


def reset_cache() -> None:
    """Clear the in-process cache and fetch-failure backoff. Used by tests and ``hermes model --refresh``."""
    global _catalog_cache, _catalog_cache_source_mtime, _catalog_cache_source_path
    with _fetch_retry_lock:
        _fetch_retry_after.clear()
    _catalog_cache = None
    _catalog_cache_source_mtime = 0.0
    _catalog_cache_source_path = ""
