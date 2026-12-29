"""Profile-scoped Home destinations. A saved chat is not itself permission to borrow a bot."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from gateway.channel_directory import SessionChannel, profile_session_channels
from gateway.config import (
    HOME_CHANNEL_LOCK, GatewayConfig, Platform, home_display_name, home_env_targets, load_gateway_config, write_home_target,
)
from gateway.config_loader import platform_blocks
from gateway.profile_routing import ProfileRoute, match_profile_route
from gateway.session_context import NON_MESSAGING_SESSION_SURFACES
from hermes_cli.config import load_env
from hermes_cli.left_core_migration import LEFT_CORE
from hermes_cli.web_routers._common import destructive_profile, http_failure
from hermes_cli.web_routers.messaging import _apply_platform_live, _current_platform_record, _load_platforms_unlocked
from hermes_cli.web_server_messaging import _messaging_platform_catalog
from hermes_cli.web_server_profiles import _is_current_profile, _profile_scope, _resolve_profile_dir
from hermes_constants import get_default_hermes_root, get_hermes_home, profile_name_for_home

if TYPE_CHECKING:
    from cron.scheduler_preflight import SharedRouteAdapters
    from gateway.run import GatewayRunner

router = APIRouter()
_PLATFORM = r"^[a-z][a-z0-9_-]{0,63}$"
_CAPABILITIES = ("cron", "send_message", "notices")


class HomeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    platform: str = Field(pattern=_PLATFORM)
    chat_id: str = Field(min_length=1, max_length=512)
    thread_id: Optional[str] = Field(default=None, min_length=1, max_length=512)
    name: Optional[str] = Field(default=None, min_length=1, max_length=256)

    @field_validator("chat_id", "thread_id", "name")
    @classmethod
    def literal(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and (value.strip() != value or not value.isprintable() or "${" in value):
            raise ValueError("Expected a literal channel identifier or label")
        return value


def _check_paths(home: Path) -> None:
    paths = (home, home / "config.yaml", home / ".env", home / "gateway.json", home / "state.db",
             home / "sessions", home / "sessions" / "sessions.json", home / "gateway_state.json")
    if home.parent.name == "profiles":
        paths += (home.parent,)
    if any(path.is_symlink() or getattr(path, "is_junction", lambda: False)() for path in paths):
        raise HTTPException(403, detail={"code": "redirected_profile_state"})


def _labels() -> dict[str, str]:
    labels = {p["id"]: p["name"] for p in _messaging_platform_catalog()
              if p["id"] not in NON_MESSAGING_SESSION_SURFACES and p["id"] != "relay"}
    # A satellite only needs the primary's plugin. Known catalog ids remain usable here.
    for row in LEFT_CORE:
        if row.platform and labels.get(row.platform) in (None, row.platform.title()):
            labels[row.platform] = row.label
    return labels


def _legacy_home(name: str, env: dict) -> dict:
    from gateway.platform_registry import platform_registry
    declared = getattr(platform_registry.get(name), "cron_deliver_env_var", "")
    keys = home_env_targets(name, declared)
    for key in sorted(keys, key=lambda k: (k != declared, k != name.upper() + "_HOME_CHANNEL", k)):
        if env.get(key):
            return {"chat_id": env[key], "name": env.get(key + "_NAME"), "thread_id": env.get(key + "_THREAD_ID")}
    return {}


def _public_home(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("chat_id"):
        return None
    return {"chat_id": str(raw["chat_id"]), "name": str(raw.get("name") or "Home"),
            "thread_id": str(raw["thread_id"]) if raw.get("thread_id") else None,
            "source": "auto_first_dm" if raw.get("source") == "auto_first_dm" else "explicit"}


def _homes(home: Path, labels: dict, config: GatewayConfig) -> dict:
    blocks = platform_blocks(home, also=frozenset(labels))
    env = load_env()
    effective = {p.value: c.home_channel.to_dict() for p, c in config.platforms.items() if c.home_channel}
    homes = {}
    for platform in labels:
        block = blocks.get(platform, {})
        if "home_channel" in block:
            target = block["home_channel"]
        else:
            target = effective.get(platform) or _legacy_home(platform, env)
        homes[platform] = _public_home(target)
    return homes


def _access(**blocked: str) -> dict:
    return {"reachability": {key: key not in blocked for key in _CAPABILITIES}, "reasons": blocked}


def _unavailable(reason: str) -> dict:
    return _access(**dict.fromkeys(_CAPABILITIES, reason))


def _connected(home: Path) -> tuple[set[str], bool]:
    """An out-of-process gateway exposes only a live, profile-projected status record."""
    from gateway.status import read_runtime_status, resolve_gateway_liveness
    from gateway.status_served import served_profile_runtime

    record = read_runtime_status(home / "gateway_state.json")
    record = served_profile_runtime(home, record) or record or {}
    live = resolve_gateway_liveness(profile_dir=home, runtime=record)
    platforms = record.get("platforms") or {}
    online = {name for name in platforms if ":" not in name
              and _current_platform_record(record, name, live).get("state") == "connected"}
    return online, live.running


def _primary_bots(primary: Path, profile: str) -> set[str]:
    from agent.runtime_scope import bind_state, scope_for_profile
    from hermes_cli.gateway_multiplex_served import recorded_served_profiles
    from hermes_cli.profiles import profile_is_standalone

    if profile_is_standalone(get_hermes_home()):
        return set()
    served = recorded_served_profiles(primary)
    if served is not None and profile not in served:
        return set()
    connected, running = _connected(primary)
    if running:
        return connected
    # Offline configuration preview only. Do not install/hydrate the primary's plugins
    # or expose its credentials, platform list or any foreign route to the caller.
    with bind_state(scope_for_profile(primary), hydrate_secrets=False, terminal=False):
        return {p.value for p in load_gateway_config(strict=True).get_connected_platforms()}


@dataclass
class _Delivery:
    profile: str
    config: GatewayConfig
    configured: set[str]
    owned: set[str]
    online: set[str]
    primary_bots: set[str]
    routes: list[ProfileRoute]
    owner_routes: list[ProfileRoute]
    shared: SharedRouteAdapters
    runner: GatewayRunner | None

    @classmethod
    def read(cls, home: Path, primary: Path, profile: str, runner):
        from cron.scheduler_preflight import SharedRouteAdapters, _primary_route_tables_for_current_home, _primary_routes
        from hermes_cli.profiles import profile_is_standalone

        config = load_gateway_config(strict=True)
        configured = {p.value for p in config.get_connected_platforms() if p != Platform.LOCAL}
        owned = configured.copy()
        own_routes, dispatch = _primary_route_tables_for_current_home()
        routes = [r for r in own_routes if r.bot_profile is None and r.profile == profile]
        shared = SharedRouteAdapters({}, routes, dispatch_routes=dispatch)
        if hasattr(runner, "_shared_bot_target_allowed"):
            primary_name = runner._primary_profile_name or "default"
            own = runner.adapters if profile == primary_name else runner._profile_adapters.get(profile, {})
            online = {p.value for p in own.copy() if p != Platform.LOCAL}
            owned.update(p.value for p in runner._profile_bot_platforms.get(profile, set()).copy())
            bots = {p.value for p in runner.adapters.copy()} if primary_name == "default" and routes else set()
        else:
            runner = None
            online, _ = _connected(home)
            bots = _primary_bots(primary, profile) if routes else set()
        owned.update(online)
        owner_routes = config.profile_routes or []
        if owned and home != primary and not profile_is_standalone(home):
            # Named adapters are dispatched by the host too. A chat in local history may
            # since have moved to a different runtime via a bot_profile rule.
            owner_routes = _primary_routes(primary, strict_managed=True)
        return cls(profile, config, configured, owned, online, bots, routes, owner_routes, shared, runner)

    def routed_channels(self):
        for route in self.routes:
            chat = route.chat_id or (route.user_id if route.platform == "telegram" else None)
            if chat and route.platform not in self.owned:
                channel = SessionChannel(route.platform, chat, route.thread_id, chat, "route", None, "default")
                if self._matches(channel):
                    yield channel

    def _matches(self, channel: SessionChannel) -> bool:
        return self.shared.serves(channel.platform, {"chat_id": channel.chat_id, "thread_id": channel.thread_id})

    def _shared_access(self, channel: SessionChannel) -> dict:
        if channel.transport_profile not in (None, "default") or not self._matches(channel):
            return _unavailable("no_matching_route")
        if channel.platform not in self.primary_bots:
            return _unavailable("primary_bot_unavailable")
        if self.runner is not None:
            platform = Platform(channel.platform)
            if not self.runner._shared_bot_target_allowed(platform, self.profile, channel.chat_id, channel.thread_id):
                return _unavailable("no_matching_route")
        # Unlike cron (per-platform borrowing), _adapters_for_profile stops borrowing
        # entirely when another bot is owned. A credentialless satellite cannot pass
        # _resolve_platform_config either. Notices only use the profile's own map.
        return _access(send_message="other_bot_owned" if self.owned else "shared_bot", notices="shared_bot")

    def access(self, channel: SessionChannel | None) -> dict:
        from gateway.outbound.send import _resolve_platform_config

        if channel is None:
            return _unavailable("home_unset")
        name = channel.platform
        if name not in self.owned:
            return self._shared_access(channel) if self.routes else _unavailable("not_configured")
        if name not in self.configured and name not in self.online:
            return _unavailable("adapter_offline")
        if channel.transport_profile and channel.transport_profile != self.profile:
            return _unavailable("different_bot")
        route = match_profile_route(self.owner_routes, name, guild_id=channel.scope_id,
                                    chat_id=channel.chat_id, thread_id=channel.thread_id,
                                    user_id=channel.user_id or (channel.chat_id if name == "telegram" else None),
                                    adapter_profile=self.profile)
        if route and route.profile != self.profile:
            return _unavailable("different_profile")
        _, _, _, error = _resolve_platform_config(name, self.config)
        blocked = {}
        if name not in self.online:
            blocked["notices"] = "adapter_offline"
        if error or name not in self.configured:
            blocked["send_message"] = "not_configured"
        return _access(**blocked)


def _candidates(home: Path, primary: Path, delivery: _Delivery, labels: dict) -> dict:
    result = {platform: {} for platform in labels}
    for channel in profile_session_channels(home, delivery.profile, primary):
        if channel.platform in labels:
            result[channel.platform].setdefault((channel.chat_id, channel.thread_id), channel)
    for channel in delivery.routed_channels():
        if channel.platform in labels:
            result[channel.platform].setdefault((channel.chat_id, channel.thread_id), channel)
    return result


def _row(platform: str, label: str, current: dict | None, channels: dict, delivery: _Delivery) -> dict:
    selected = None
    if current:
        key = current["chat_id"], current["thread_id"]
        selected = channels.get(key) or SessionChannel(platform, *key, current["name"], "home", None, None)
    candidates = [{"chat_id": c.chat_id, "thread_id": c.thread_id, "name": c.name, "chat_type": c.chat_type,
                   "session_id": c.session_id, **delivery.access(c)} for c in channels.values()]
    return {"platform": platform, "name": label, "home_channel": current, "candidates": candidates,
            **delivery.access(selected)}


def _prepare(profile: str | None) -> None:
    home = get_hermes_home() if _is_current_profile(profile) else _resolve_profile_dir((profile or "").strip())
    _check_paths(home)
    _check_paths(get_default_hermes_root())
    _load_platforms_unlocked(profile)


def _list_channels(profile: str | None, runner) -> dict:
    _prepare(profile)
    with _profile_scope(profile):
        home, primary = get_hermes_home(), get_default_hermes_root()
        name = profile_name_for_home(home) or "default"
        labels = _labels()
        delivery = _Delivery.read(home, primary, name, runner)
        channels = _candidates(home, primary, delivery, labels)
        current = _homes(home, labels, delivery.config)
        return {"profile": name, "platforms": [
            _row(pid, label, current[pid], channels[pid], delivery) for pid, label in labels.items()
        ]}


def _selection(body: HomeSelection, home: Path, primary: Path, delivery: _Delivery) -> tuple[dict, dict]:
    channels = _candidates(home, primary, delivery, {body.platform: {}})
    channel = channels[body.platform].get((body.chat_id, body.thread_id))
    if channel is None:
        raise HTTPException(403, detail={"code": "unknown_channel"})
    access = delivery.access(channel)
    if not any(access["reachability"].values()):
        raise HTTPException(409, detail={"code": "channel_unreachable", **access})
    target = {"platform": body.platform, "chat_id": channel.chat_id, "source": "explicit",
              "name": body.name or home_display_name(channel.name, channel.chat_id)}
    # Only accept identity fields from the stored origin, never the client.
    for key in ("thread_id", "scope_id", "user_id"):
        if value := getattr(channel, key):
            if not isinstance(value, (str, int)) or "${" in str(value):
                raise HTTPException(422, detail={"code": "invalid_channel"})
            target[key] = str(value)
    return target, access


def _save_channel(profile: str | None, platform: str, body: HomeSelection | None, runner) -> dict:
    _prepare(profile)
    with _profile_scope(profile):
        home, primary = get_hermes_home(), get_default_hermes_root()
        name = profile_name_for_home(home) or "default"
        if platform not in _labels():
            raise HTTPException(400, detail={"code": "invalid_platform"})
        if body is not None:
            delivery = _Delivery.read(home, primary, name, runner)
            target, access = _selection(body, home, primary, delivery)
        else:  # A revoked route must never trap an obsolete Home.
            target, access = None, _unavailable("home_unset")
        with HOME_CHANNEL_LOCK:
            write_home_target(platform, target, enabled_if_new=False)
    # Never wait on the control socket with the request's profile or config locks held.
    live = _apply_platform_live(name, platform)
    return {"ok": True, "profile": name, "platform": platform, "home_channel": _public_home(target),
            "hot_served": live["applied"], "live": live, **access}


@router.get("/api/messaging/channels")
async def get_messaging_channels(request: Request, profile: str | None = None):
    with http_failure("Home channel lookup failed", 503, detail="Channel lookup unavailable"):
        return await asyncio.to_thread(_list_channels, profile, getattr(request.app.state, "gateway_runner", None))


@router.put("/api/messaging/home-channel")
async def put_home_channel(request: Request, body: HomeSelection, profile: str | None = None):
    profile = destructive_profile(profile, "PUT /api/messaging/home-channel")
    with http_failure("Home channel update failed", 503, detail="Channel update unavailable"):
        return await asyncio.to_thread(_save_channel, profile, body.platform, body,
                                       getattr(request.app.state, "gateway_runner", None))


@router.delete("/api/messaging/home-channel")
async def delete_home_channel(request: Request, platform: str = Query(pattern=_PLATFORM), profile: str | None = None):
    profile = destructive_profile(profile, "DELETE /api/messaging/home-channel")
    if await request.body():
        raise HTTPException(400, detail={"code": "unexpected_body"})
    with http_failure("Home channel clear failed", 503, detail="Channel update unavailable"):
        return await asyncio.to_thread(_save_channel, profile, platform, None,
                                       getattr(request.app.state, "gateway_runner", None))
