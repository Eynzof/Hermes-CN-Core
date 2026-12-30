"""Desktop launch policy for selected outbound clients. Never change the process proxy env.

This is routing only. URL admissibility and credential scope remain the caller's
responsibility. Resolve after dotenv, at client creation, including in routed profiles.
"""
from __future__ import annotations

import importlib.util
import os
import re
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from agent.proxy_bypass import (
    LOOPBACK_HOSTS, is_local_model_host, is_direct_connect_host, no_proxy_entries,
    should_bypass_proxy, split_host_port,
)
from hermes_constants import MANAGED_PROXY_KEYS, MANAGED_PROXY_MODE
from utils import normalize_proxy_url, sanitize_no_proxy_entries

_SCHEMES = ("http", "https", "socks5", "socks5h")
_PROXY_KEYS = frozenset(f"{prefix}_PROXY" for prefix in
                        ("HTTP", "HTTPS", "ALL", "NO", "DDGS", "PRIMP", "WS", "WSS", "SOCKS"))
_URL = "HERMES_MANAGED_PROXY_URL"
_VERSION = "HERMES_MANAGED_PROXY_VERSION"
_BYPASS = "HERMES_MANAGED_PROXY_BYPASS"


def managed_launch() -> bool:
    return MANAGED_PROXY_MODE in os.environ


class ProxyConfigurationError(ValueError):
    """Safe to show even when the rejected input contained credentials."""


def _manual_url(raw: str) -> str | None:
    if not raw or re.search(r"[\x00-\x20\x7f@?#%\\]", raw):
        return None
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme not in _SCHEMES or not parsed.hostname or not parsed.port
                or parsed.path not in ("", "/") or parsed.username is not None):
            return None
        if not re.fullmatch(r"[a-zA-Z0-9._:-]+", parsed.hostname):
            return None
    except ValueError:
        return None
    return raw


def _os_proxies() -> dict:
    # getproxies() short-circuits even on *only* NO_PROXY. Do not mutate
    # os.environ or install a process-wide opener to recover the OS layer.
    for name in ("getproxies_macosx_sysconf", "getproxies_registry"):
        discover = getattr(urllib.request, name, None)
        if discover:
            return discover()
    return {}


def _sources():
    from agent.secret_scope import current_secret_scope, serves_routed_profile
    from hermes_cli.env_loader import proxy_env_sources

    owners = proxy_env_sources()
    values = {k: v for k, v in os.environ.items() if k.upper() in _PROXY_KEYS}
    scope = current_secret_scope()
    routed = scope is not None and serves_routed_profile()
    if routed:
        # Never re-read the launch profile's proxy credentials via getproxies()
        # after removing them from the served profile's mapping.
        for k in tuple(values):
            if owners.get(k) == "dotenv":
                values.pop(k)
                owners.pop(k)
        for k, v in scope.items():
            if k.upper() in _PROXY_KEYS and owners.get(k) != "admin":
                values[k] = v
                owners[k] = "dotenv"
    ordered = sorted(values, key=lambda k: ({"admin": 2, "dotenv": 1}.get(owners.get(k), 0), k.islower()))
    effective = {k.upper(): (values[k], owners.get(k)) for k in ordered}
    bypass = [v for k, v in values.items() if k.upper() == "NO_PROXY"]
    return effective, {k: owners[k] for k in ordered if k in owners}, bypass, routed


def _system_proxies(effective, routed):
    if not routed:
        proxies = urllib.request.getproxies()
        if any(proxies.get(k) for k in ("http", "https", "all")) or not proxies:
            return proxies
        return {**_os_proxies(), **proxies}
    proxies = {name[:-6].lower(): value for name, (value, _) in effective.items()
               if value and name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    return proxies or _os_proxies()


def _route(scheme, effective, fallback):
    # An administrator's ALL_PROXY also outranks a user's scheme-specific key.
    for owner in ("admin", "dotenv"):
        for key in (scheme.upper() + "_PROXY", "ALL_PROXY"):
            value, source = effective.get(key, (None, None))
            if source == owner:
                return normalize_proxy_url(value)
    return normalize_proxy_url(fallback.get(scheme) or fallback.get("all"))


def _configured_model_hosts() -> set[str]:
    from agent.secret_scope import current_secret_scope
    from hermes_cli.config import load_config_readonly

    scope = current_secret_scope()
    env = os.environ if scope is None else scope
    endpoints = [env.get(k) for k in ("OLLAMA_HOST", "LM_BASE_URL", "LLAMA_CPP_BASE_URL")]
    config = load_config_readonly()
    model = config.get("model")
    local = ("ollama", "lmstudio", "llamacpp", "llama.cpp", "llama-cpp")
    if isinstance(model, dict) and model.get("provider") in local:
        endpoints.append(model.get("base_url"))
    providers = config.get("providers")
    if isinstance(providers, dict):
        for name in local:
            item = providers.get(name)
            if isinstance(item, dict):
                endpoints.append(item.get("base_url") or item.get("api") or item.get("url"))
    hosts = set()
    for value in endpoints:
        if value:
            try:
                hosts.add(split_host_port(str(value))[0])
            except ValueError:
                continue  # one malformed provider must not break the others
    return hosts


def local_model_url(url: str) -> bool:
    try:
        _ = urlsplit(url).port  # malformed ports are not valid model endpoints
    except ValueError:
        return False
    host, _ = split_host_port(url)
    return bool(host) and (is_local_model_host(host) or host in _configured_model_hosts())


def _capabilities() -> dict[str, list[str]]:
    def supported(name, socks):
        if importlib.util.find_spec(name) is None:
            return []
        return list(_SCHEMES if importlib.util.find_spec(socks) else _SCHEMES[:2])

    return {
        "httpx": supported("httpx", "socksio"),
        "requests": supported("requests", "socks"),
        "ddgs": list(_SCHEMES) if importlib.util.find_spec("ddgs") and importlib.util.find_spec("primp") else [],
        "aiohttp": [],
        "mcpHttp": supported("mcp", "socksio"),
    }


@dataclass(frozen=True)
class ProxyPolicy:
    mode: str
    version: str | None
    managed: bool
    conflicts: tuple[tuple[str, str], ...]
    http: str | None = field(repr=False)
    https: str | None = field(repr=False)
    bypass: str = field(repr=False)
    use_system_bypass: bool
    search_overrides: tuple[tuple[str, str], ...] = field(repr=False)

    @property
    def invalid(self) -> bool:
        return any(source == "security" for _, source in self.conflicts)

    def proxy_for(self, url: str, *, model: bool = False) -> str | None:
        host, _ = split_host_port(url)
        if is_direct_connect_host(host) or host.endswith(".local") or (model and host and local_model_url(url)):
            return None
        if self.invalid:
            raise ProxyConfigurationError("Invalid managed proxy settings")
        if should_bypass_proxy(url, no_proxy_value=self.bypass):
            return None
        if self.use_system_bypass and host and urllib.request.proxy_bypass(host):
            return None
        return self.http if urlsplit(url).scheme == "http" else self.https

    def status(self) -> dict:
        scheme = None
        address = self.https or self.http
        if address and not self.invalid and "*" not in no_proxy_entries(self.bypass):
            candidate = address.partition(":")[0].lower()
            if candidate in _SCHEMES:
                scheme = candidate
        return {
            "managedVersion": self.version, "mode": self.mode, "effectiveScheme": scheme,
            "stackCapabilities": _capabilities(),
            "conflicts": [{"key": key, "source": source} for key, source in self.conflicts],
            "loopbackEnforced": True,
        }

    def worker_env(self, env: dict[str, str]) -> dict[str, str]:
        """DDGS/primp use standard auto-matching only when special overrides are absent."""
        out = {k: v for k, v in env.items() if k.upper() not in MANAGED_PROXY_KEYS}
        if self.invalid:
            raise ProxyConfigurationError("Invalid managed proxy settings")
        if not self.managed:
            return out
        # Rebuild special overrides from the active profile, never from the
        # launch profile's subprocess environment. Explicit DDGS/PRIMP values
        # disable automatic bypass matching, so never invent one for a snapshot.
        out = {k: v for k, v in out.items() if k.upper() not in _PROXY_KEYS}
        # HTTPX cannot compile bracketed IPv6 entries in NO_PROXY. Normalize
        # only the child env, before merging the mandatory loopback entries.
        bypass = no_proxy_entries(sanitize_no_proxy_entries(self.bypass))
        if "*" in bypass:
            out["NO_PROXY"] = out["no_proxy"] = "*"
            return out
        for key, value in (("HTTP_PROXY", self.http), ("HTTPS_PROXY", self.https), *self.search_overrides):
            if value:
                if "@" in value:
                    raise ProxyConfigurationError("Authenticated proxy cannot be forwarded to a worker")
                out[key] = out[key.lower()] = value
        if self.mode == "system" and not (self.http or self.https or bypass):
            return out
        direct = self.mode == "direct" and not (self.http or self.https)
        entries = dict.fromkeys([*bypass, *LOOPBACK_HOSTS, "127.0.0.0/8", ".localhost"])
        out["NO_PROXY"] = out["no_proxy"] = "*" if direct else ",".join(entries)
        return out


def current_policy() -> ProxyPolicy:
    mode = os.environ.get(MANAGED_PROXY_MODE, "system")
    version = os.environ.get(_VERSION)
    conflicts = {}
    if mode not in ("system", "direct", "manual"):
        mode = "system"
        conflicts[MANAGED_PROXY_MODE] = "security"
    if version is not None and not re.fullmatch(r"[0-9]{1,20}", version):
        version = None
        conflicts[_VERSION] = "security"
    manual = _manual_url(os.environ.get(_URL, "")) if mode == "manual" else None
    if mode == "manual" and not manual:
        conflicts[_URL] = "security"
    effective, sources, exceptions, routed = _sources()
    bypass = no_proxy_entries(os.environ.get(_BYPASS, ""))
    bypass.extend(no_proxy_entries(",".join(exceptions)))
    if mode != "system":
        conflicts.update(sources)
    if mode == "manual" and "*" in bypass and not any(k.upper() == "NO_PROXY" for k in sources):
        conflicts["NO_PROXY"] = "environment"
    system = mode == "system"
    proxies = _system_proxies(effective, routed) if system else {"all": manual}
    bypass.extend(no_proxy_entries(proxies.get("no") or ""))
    http = _route("http", effective, proxies)
    https = _route("https", effective, proxies)
    overrides = tuple((k, v) for k, (v, owner) in effective.items()
                      if k in ("DDGS_PROXY", "PRIMP_PROXY") and (system or owner))
    return ProxyPolicy(mode, version, managed_launch(), tuple(sorted(conflicts.items())),
                       http, https, ",".join(dict.fromkeys(bypass)), system and not routed, overrides)
