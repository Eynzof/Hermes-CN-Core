"""Conversation-affinity request headers for session-aware relays and proxies.

Session headers share one merge point:

* ``x-opencode-session`` — OpenCode (opencode.ai Zen/Go relay) pins requests that share this
  value to the same upstream backend, which keeps its prompt cache warm across the turns of one
  conversation. Always sent to OpenCode targets.
* ``CommandCode-Session-Id`` — required for Chat, Responses and Messages on CommandCode.
* ``providers.<name>.session_affinity_header`` — an opt-in header NAME on a custom provider entry
  (default off). Session-aware proxies fronting a stateful backend (LiteLLM's ``x-litellm-session-id``,
  self-hosted Claude/OpenAI gateways) otherwise classify an agent-loop request whose last message is
  a ``tool_result`` as a new conversation and replay the whole history upstream (#86241, #104449).

The value only has to be opaque and consistent per conversation, so it is derived the same way as
the other affinity hints Hermes already sends (OpenRouter's sticky ``session_id``, xAI's
``x-grok-conv-id``): the host-declared routing scope first (a host that names its own conversation,
#96811), then the ambient conversation ROOT (stable across compaction rotation and delegate trees),
then the physical session id — normalized through ``_cache_scope_from_session_id`` so cron fires of
one job share a scope. Auxiliary calls (compression, titles, vision, MoA) have no session handle and
resolve the ambient value, so they stay on the conversation's backend too (#70820).

Every request — main turn on any transport, auxiliary calls — goes through
:func:`merge_session_affinity_headers` so the headers cannot drift per code path.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping
from typing import Any, Optional

from utils.urls import base_url_host_matches

OPENCODE_SESSION_HEADER = "x-opencode-session"
COMMANDCODE_SESSION_HEADER = "CommandCode-Session-Id"
_COMMANDCODE_ID = re.compile(r"[!-~]{1,256}")
COMMANDCODE_PROVIDERS = frozenset({"commandcode", "commandcode-chat", "commandcode-anthropic", "commandcode-claude"})


def opencode_transport(provider: Optional[str], model: Optional[str], base_url: Optional[str]) -> tuple[Optional[str], str]:
    """``(api_mode, base_url)`` re-derived per model for an OpenCode relay target; ``(None, base_url)`` otherwise.

    OpenCode Zen/Go serve Responses-only (``gpt-*``, ``grok-*``, ``muse-spark``), Anthropic-wire
    (``minimax-*``, ``qwen*``, ``claude-*``) and chat/completions models behind one provider, so a
    provider-level or persisted ``api_mode`` is wrong for every model but the one it was saved for.
    The main runtime (``hermes_cli/runtime_provider.py``) always re-derives from the effective model;
    auxiliary resolution must agree or ``gpt-5.6-luna`` compression 500s on /chat/completions (#98799).
    Built-in families, custom entries named after one (``opencode-go-bridge``, #85589) and opencode.ai
    hosts all count.
    """
    from hermes_cli.models import normalize_opencode_base_url, normalize_opencode_model_id, opencode_model_api_mode
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider, _opencode_family_for_custom

    url = str(base_url or "")
    family = _opencode_family_for_custom(str(provider or ""), url)
    if family is None:
        return None, url
    # A custom entry that declares its own api_mode keeps it, exactly like the main runtime
    # (_resolve_named_custom_runtime only re-derives when the entry has none).
    if (_get_named_custom_provider(str(provider or "")) or {}).get("api_mode"):
        return None, url
    # ``<provider>/<model>`` config ids are stripped against the entry name before the family lookup.
    api_mode = opencode_model_api_mode(family, normalize_opencode_model_id(provider, model))
    return api_mode, normalize_opencode_base_url(provider, api_mode, url)


def is_opencode_target(provider: Optional[str], base_url: Optional[str]) -> bool:
    """True when *provider* or *base_url* addresses the OpenCode relay.

    Matches the built-in opencode-zen/go providers, custom
    ``opencode-<family>-*`` providers, and any base_url hosted on opencode.ai.
    """
    try:
        from hermes_cli.models import opencode_provider_family

        if opencode_provider_family(provider) is not None:
            return True
    except Exception:
        pass
    try:
        from agent.anthropic_endpoints import _is_opencode_endpoint

        return _is_opencode_endpoint(str(base_url or ""))
    except Exception:
        return False


def is_commandcode_target(provider: Optional[str], base_url: Optional[str]) -> bool:
    """Recognize the two CommandCode profiles, their aliases and custom routes on this domain."""
    name = str(provider or "").strip().lower()
    if name in COMMANDCODE_PROVIDERS:
        return True
    try:
        return base_url_host_matches(str(base_url or ""), "commandcode.ai")
    except ValueError:  # malformed URL, e.g. an unmatched IPv6 bracket
        return False


def resolve_affinity_key(session_id: Optional[str] = None) -> str:
    """Return the normalized rotation-stable conversation affinity key ("" when unknown)."""
    try:
        from agent.portal_tags import get_affinity_scope, get_conversation_context
        from agent.transports.codex import _cache_scope_from_session_id

        return _cache_scope_from_session_id(get_affinity_scope() or get_conversation_context() or session_id)
    except Exception:
        return str(session_id or "")


def opencode_session_headers(
    provider: Optional[str],
    base_url: Optional[str],
    session_id: Optional[str] = None,
) -> dict[str, str]:
    """Return ``{"x-opencode-session": <key>}`` for OpenCode targets, else ``{}``.

    OpenCode targets always get a key: when no conversation/session key resolves, an
    ephemeral ``oneshot-<hex>`` value is generated (OpenCode Go rejects requests without
    the header, #105841)."""
    if not is_opencode_target(provider, base_url):
        return {}
    key = resolve_affinity_key(session_id)
    if not key:
        # Stateless one-shot requests (commit messages, summaries, standalone prompts outside
        # a session) lack an ambient conversation or session id. OpenCode Go strictly requires
        # x-opencode-session on every request (HTTP 400 MissingSessionID if absent, #105841)
        # so generate an ephemeral session id fallback.
        key = f"oneshot-{uuid.uuid4().hex[:16]}"
    return {OPENCODE_SESSION_HEADER: key}


def commandcode_session_headers(
    provider: Optional[str], base_url: Optional[str], session_id: Optional[str] = None,
) -> dict[str, str]:
    """Keep a visible ASCII key as-is. Digest other scopes so rotation never splits a conversation."""
    if not is_commandcode_target(provider, base_url):
        return {}
    key = resolve_affinity_key(session_id)
    if not key.strip():
        key = f"oneshot-{uuid.uuid4().hex[:16]}"
    elif not _COMMANDCODE_ID.fullmatch(key):
        key = hashlib.sha256(key.encode("utf-8", errors="surrogatepass")).hexdigest()
    return {COMMANDCODE_SESSION_HEADER: key}


def _commandcode_fields(headers: Any) -> dict[str, Any]:
    if not isinstance(headers, Mapping):
        return {}
    return {k: v for k, v in headers.items() if str(k).lower() == COMMANDCODE_SESSION_HEADER.lower()}


def _commandcode_pin(fields: dict[str, Any]) -> Optional[tuple[str, str]]:
    """Last usable spelling wins. SDK omission sentinels are not session IDs."""
    for name, value in reversed(fields.items()):
        if isinstance(value, str) and _COMMANDCODE_ID.fullmatch(value):
            return name, value
    return None


def _merge_commandcode_header(
    headers: dict[str, Any], generated: dict[str, str], *, defaults: dict[str, Any], request_headers: Any = None,
) -> dict[str, Any]:
    extra = dict(headers)
    supplied = _commandcode_fields(extra)
    for key in supplied:
        del extra[key]
    pin = _commandcode_pin(supplied) or _commandcode_pin(_commandcode_fields(request_headers))
    if not pin:
        if _commandcode_pin(defaults):
            return extra  # The SDK already sends this value.
        # Messages and direct probes do not inherit model.default_headers. Only forward this field.
        from agent.auxiliary_client import _apply_user_default_headers

        pin = _commandcode_pin(_commandcode_fields(_apply_user_default_headers(None)))
    name, value = pin or (COMMANDCODE_SESSION_HEADER, generated[COMMANDCODE_SESSION_HEADER])
    # SDKs merge case-sensitive dictionaries before constructing HTTP headers. Replace even
    # an unusable default under its exact spelling or it can reach the wire alongside the new ID.
    extra[next(iter(defaults), name)] = value
    return extra


def commandcode_request_headers(
    base_url: str, headers: dict[str, str], *, provider: Optional[str] = None,
) -> dict[str, str]:
    """Apply CommandCode affinity to a direct inference POST outside the agent/auxiliary builders."""
    generated = commandcode_session_headers(provider, base_url)
    return _merge_commandcode_header(headers, generated, defaults={}) if generated else headers


def _client_session_defaults(client: Any) -> dict[str, Any]:
    # Auxiliary Responses and Messages shims expose the SDK client through _real_client.
    sdk = getattr(client, "_real_client", client)
    defaults = getattr(sdk, "_custom_headers", None)
    if defaults is None:
        defaults = getattr(sdk, "default_headers", None)
    return _commandcode_fields(defaults)


def custom_provider_session_affinity_headers(
    base_url: Optional[str],
    session_id: Optional[str] = None,
) -> dict[str, str]:
    """Return ``{<session_affinity_header>: <key>}`` when the route's provider entry declares one, else ``{}``."""
    try:
        from hermes_cli.config import get_custom_provider_session_affinity_header

        header = get_custom_provider_session_affinity_header(str(base_url or ""))
    except Exception:
        return {}
    if not header:
        return {}
    key = resolve_affinity_key(session_id)
    return {header: key} if key else {}


def merge_session_affinity_headers(
    kwargs: dict[str, Any],
    provider: Optional[str],
    base_url: Optional[str],
    session_id: Optional[str] = None,
    *,
    client: Any = None,
    default_headers: Optional[dict[str, str]] = None,
    request_headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Merge the affinity header(s) into ``kwargs["extra_headers"]`` (in place).

    Existing per-request headers win, so a caller-pinned value is preserved.
    CommandCode also honors client defaults and per-call overrides on the Messages wire.
    """
    headers = opencode_session_headers(provider, base_url, session_id)
    headers.update(custom_provider_session_affinity_headers(base_url, session_id))
    commandcode = commandcode_session_headers(provider, base_url, session_id)
    if commandcode:
        # A custom session_affinity_header can name the same field. Apply its wire bounds once.
        for duplicate in _commandcode_fields(headers):
            del headers[duplicate]
        defaults = (_client_session_defaults(client) or _commandcode_fields(default_headers)
                    or _commandcode_fields(kwargs.get("default_headers")))
        extra = _merge_commandcode_header(
            kwargs.get("extra_headers") or {}, commandcode, defaults=defaults, request_headers=request_headers)
        if extra:
            kwargs["extra_headers"] = extra
        else:
            kwargs.pop("extra_headers", None)
    if headers:
        existing = kwargs.get("extra_headers")
        merged = dict(existing) if isinstance(existing, dict) else {}
        for key, value in headers.items():
            merged.setdefault(key, value)
        kwargs["extra_headers"] = merged
    return kwargs
