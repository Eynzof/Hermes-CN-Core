"""BackupDataContract v1. Static policy is available without reading any installation."""
from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

from agent.memory_provider import is_core_memory_provider
from agent.runtime_scope import bind_profile_scope
from hermes_cli import backup, backup_keep_host
from hermes_cli.backup_restore import _declared_roots
from hermes_cli.config import cfg_get
from hermes_cli.config_backend import ConfigBackendUnavailable, inspecting_config
from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.home_data_layout import (
    CREDENTIAL_STORE_DIRS, HOME_SECRET_FILES, HOST_MANAGED_ROOT_DIRS, INSTALLATION_SHARED_FILES,
    PROFILE_EXCLUDED_SUFFIXES, PROXY_TOKEN_FILE,
)
from hermes_constants import PROFILE_ID_RE, get_default_hermes_root, named_profile_is_live
from plugins import memory

logger = logging.getLogger(__name__)


def _profile_homes(root: Path, granted_home: Path | None = None) -> Iterator[tuple[str, Path]]:
    """A native ticket names one canonical home. Never load plugins or configs for its siblings."""
    if granted_home is None or granted_home == root:
        yield "default", root
        if granted_home is not None:
            return
    profiles = root / "profiles"
    if backup._is_link_path(profiles) or not profiles.is_dir():
        return
    if granted_home is not None and granted_home.parent != profiles:
        return
    candidates = (granted_home,) if granted_home is not None else sorted(profiles.iterdir())
    for home in candidates:
        if (home.name != "default" and PROFILE_ID_RE.fullmatch(home.name)
                and not backup._is_link_path(home) and named_profile_is_live(home)):
            yield home.name, home


def _profile_descriptor(root: Path, name: str, home: Path) -> dict:
    """Only inspect the active provider. Loader failures must be distinguishable from no external state."""
    provider_name = None
    paths: list[str] = []
    error = None
    stage = "read the profile configuration"
    try:
        with bind_profile_scope(home, hydrate_secrets=False):
            config = load_user_config_effective(fail_closed=True, backup=False)
            provider_name = (cfg_get(config, "memory", "provider") or "").strip() or None
            if provider_name and not is_core_memory_provider(provider_name):
                stage = "load the configured memory provider"
                provider = memory.load_memory_provider(provider_name, register_skills=False)
                if provider is None:
                    error = "Cannot load the configured memory provider. Check its installation and enabled state."
                else:
                    stage = "read the memory provider's backup_paths()"
                    roots = _declared_roots(provider.backup_paths(), Path.home().resolve())
                    paths = sorted(str(path) for path in roots if path.exists())
    except (ConfigBackendUnavailable, Exception) as exc:
        # Never send third-party exception text (potential credentials) in the API response.
        error = f"Cannot {stage} ({type(exc).__name__}). Check this profile before backing it up."
        logger.debug("Backup discovery for profile %r: %s", name, error, exc_info=True)
    return {
        "name": name, "relative_home": home.relative_to(root).as_posix(),
        "memory_provider": provider_name, "external_backup_paths": paths, "external_backup_error": error,
    }


def build_backup_data_contract(
    hermes_root: Path | None = None, *, include_runtime_discovery: bool = False, granted_home: Path | None = None,
) -> dict:
    """Static policy is shared. A native grant scopes both runtime fields to its own live home."""
    contract = {
        "schema_version": 1,
        "excluded_dirs": sorted(backup._EXCLUDED_DIRS),
        "excluded_root_dirs": sorted(backup._EXCLUDED_ROOT_DIRS),
        "excluded_backup_root_dirs": sorted(backup._EXCLUDED_BACKUP_ROOT_DIRS),
        "cn_excluded_root_dirs": sorted(backup._CN_EXCLUDED_ROOT_DIRS),
        "host_managed_root_dirs": sorted(HOST_MANAGED_ROOT_DIRS),
        "kept_cache_subdirs": sorted(backup._KEPT_CACHE_SUBDIRS),
        "sqlite_sidecar_suffixes": sorted(backup._SQLITE_SIDECAR_SUFFIXES),
        "excluded_suffixes": sorted(PROFILE_EXCLUDED_SUFFIXES),
        "excluded_names": sorted(backup._EXCLUDED_NAMES | {PROXY_TOKEN_FILE}),
        "excluded_prefixes": sorted(backup._EXCLUDED_PREFIXES),
        "secret_files": sorted(HOME_SECRET_FILES),
        "credential_store_dirs": sorted(CREDENTIAL_STORE_DIRS),
        "installation_shared_files": sorted(INSTALLATION_SHARED_FILES),
    }
    if not include_runtime_discovery:
        return contract
    with inspecting_config():
        root = hermes_root or get_default_hermes_root()
        if granted_home is not None:
            root = root.resolve()  # Native profile IDs are absolute, resolved paths.
        contract["profiles"] = [_profile_descriptor(root, name, home)
                                for name, home in _profile_homes(root, granted_home)]
        if not contract["profiles"]:
            # A named home can retire after the ticket was admitted. Never fall back to the launch home.
            return {**contract, "bot_platforms": {}}
        with bind_profile_scope(granted_home or root, hydrate_secrets=False):
            contract["bot_platforms"] = {
                key: {"label": label, "enable_env": list(names)}
                for key, (label, names) in backup_keep_host._bot_platforms().items()
            }
    return contract
