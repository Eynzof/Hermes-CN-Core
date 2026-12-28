"""[CN-fork] P-209: credential-free projections of a session's selected primary route."""
from __future__ import annotations

import hashlib
import json
from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlsplit, urlunsplit

from gateway.session_route_identity import _named_entry, resolved_route
from hermes_cli.route_identity import normalize_route_base_url
from hermes_cli.runtime_provider_custom import _entry_url, _matching_custom_identities


class PendingRouteView(TypedDict):
    model: str
    provider: str
    token: str
    state: Literal["queued", "awaiting_confirm"]


class RouteConflict(TypedDict):
    dropped_model: str
    dropped_provider: NotRequired[str]
    reason: str


class RouteView(TypedDict):
    model: str
    provider: str
    base_url: NotRequired[str]
    api_mode: NotRequired[str]
    provider_label: NotRequired[str]
    source: Literal["session_pick", "profile_default", "frozen"]
    revision: int
    token: str
    pending: NotRequired[PendingRouteView]
    conflict: NotRequired[RouteConflict]


def endpoint(raw) -> str:
    try:
        url = urlsplit(str(raw or "").strip())
        if url.scheme not in {"http", "https"} or not url.hostname:
            return ""
        host = url.netloc.rsplit("@", 1)[-1]
        return normalize_route_base_url(urlunsplit((url.scheme, host, url.path, "", "")))
    except ValueError:
        return ""


def identity(block, config) -> tuple[str, str]:
    """Resolve only against the supplied snapshot. Never consult another profile's endpoint catalog."""
    block = block if isinstance(block, dict) else {}
    provider, url = resolved_route(block, config)
    url = endpoint(url or block.get("base_url"))
    if provider == "auto" and url:
        provider = "custom"
    if provider == "custom" and url:
        owners = _matching_custom_identities(lambda entry: endpoint(_entry_url(entry)) == url, config)
        requested = str(block.get("requested_provider") or "")
        if requested and requested != "custom":
            named, _ = resolved_route({"provider": requested}, config)
            if named in owners:
                return named, url
        if len(owners) == 1:
            # Use the unique owner in this profile without an ambient endpoint lookup.
            provider = owners[0]
    return provider, url


def canonical_profile_target(config):
    block = config.get("model") or {}
    if isinstance(block, str):
        return block.strip(), ""
    provider, _ = identity(block, config)
    return str(block.get("default") or "").strip(), "" if provider == "auto" else provider


def target_matches(pick, config) -> bool:
    if not isinstance(pick, (list, tuple)) or len(pick) != 2:
        return False
    model, provider = canonical_profile_target(config)
    if str(pick[0] or "").strip() != model:
        return False
    original = str(pick[1] or "").strip()
    if original == provider:
        return True
    # [CN-fork] P-209: the old marker has no URL. A newer endpoint is no proof of its owner.
    return canonical_profile_target({**config, "model": {"provider": original}})[1] == provider


def route_values(model, block, config):
    block = block if isinstance(block, dict) else {}
    provider, url = identity(block, config)
    entry = _named_entry(provider, config) or {}
    mode = str(block.get("api_mode") or entry.get("api_mode") or "").strip().lower()
    if not mode and (provider == "custom" or provider.startswith("custom:")):
        from hermes_cli.runtime_provider import _detect_api_mode_for_url
        mode = _detect_api_mode_for_url(url) or "chat_completions"
    return {"model": str(model or "").strip(), "provider": provider, "base_url": url, "api_mode": mode}


def route_token(session_id, values):
    parts = (session_id, values["model"], values["provider"], values["base_url"], values["api_mode"])
    return "rt1:" + hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:32]


def pending_view(sid, values, state="queued"):
    return PendingRouteView(model=values["model"], provider=values["provider"], token=route_token(sid, values),
                            state=state)


def pending_route(sid, pick, config, profile):
    state = "awaiting_confirm" if "awaiting_confirm" in pick else "queued"
    if "preview" in pick:
        # [CN-fork] P-209: keep the client's target stable until the switch is revalidated at claim.
        return PendingRouteView(**pick["preview"], state=state)
    # Compatibility for slots stored before previews were recorded.
    payload = pick["payload"]
    model = payload["model"]
    if model.lower() == "reset":
        config = profile or {}
        block = config.get("model") or {}
        model = block.get("default") or block.get("model")
    else:
        block = config.get("model") or {}
        if payload.get("provider"):
            target = {"provider": payload["provider"]}
            if identity(target, config)[0] != identity(block, config)[0]:
                block = target
    return pending_view(sid, route_values(model, block, config), state)


def resolve_effective_session_route(session_id, policy, profile, revision=0, *, deferred=None, conflict=None,
                                    picked=False, default_model=None, pending_profile=None) -> RouteView:
    """Pure selection from an already-read profile and policy. No agent, secret lookup or stored execution."""
    config, model = policy.effective(secrets=False, profile=profile)
    block = config.get("model") or {}
    if default_model and not block.get("selection_profile"):
        model, block = default_model, {"provider": "nous"}
    values = route_values(model, block, config)
    following = policy.follows_profile and profile is not None
    held = following and block.get("selection_profile") is not None
    source = "profile_default" if following else "frozen"
    if held or (not following and picked):
        source = "session_pick"
    view = RouteView(**values, source=source, revision=revision, token=route_token(session_id, values))
    if deferred and "application_id" in deferred:
        if pending_profile is not None:
            from gateway.session_mutation_model import with_provider_catalog
            config = with_provider_catalog(config, pending_profile)
            profile = pending_profile
        view["pending"] = pending_route(session_id, deferred, config, profile)
    if conflict:
        view["conflict"] = conflict
    return view


def fields(route):
    return {"route": route, "model": route["model"], "provider": route["provider"]} if route else {}


def execution_fields(route, fallback_from=None):
    return {"executed_route": {k: route[k] for k in ("model", "provider", "base_url", "api_mode")},
            "fallback_from": fallback_from}


def executed_route(agent, config):
    block = {key: getattr(agent, key, None) for key in ("provider", "requested_provider", "base_url", "api_mode")}
    values = route_values(getattr(agent, "model", ""), block, config)
    # Compare concrete transport fields. A missing field on a stale agent must never
    # be backfilled from the very selection against which the agent is being checked.
    values["base_url"] = endpoint(block["base_url"])
    values["api_mode"] = str(block["api_mode"] or "").strip().lower()
    return values
