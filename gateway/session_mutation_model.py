"""Resolve explicit model changes using the existing source model switch pipeline."""
import asyncio
import json
import logging
from dataclasses import asdict, replace
from typing import NamedTuple

from gateway.session_route_identity import ROUTE_BOUND_KEYS
from hermes_cli.model_switch import redact_switch_error
from hermes_cli.runtime_provider_missing_key import switch_probe_key
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)


class _Route(NamedTuple):
    provider: str
    model: str
    base_url: str
    api_key: object  # a callable bearer (Azure Entra) stays callable


def _current_route(authority, live, old):
    """``(config, route)`` the session runs now, both from ONE read of the owning profile.

    A following session runs the profile's current route, so its frozen creation endpoint beside
    the current key would send that key to a host the profile left. Main switched from the live
    runtime's whole tuple (``tui_gateway.model_switch._current_model_runtime``). The provider is
    the configured name: a named ``providers:`` entry resolves to the bare ``custom`` class, and a
    pick on the same entry must not read as a route change. Only the session's own route counts:
    a fallback is where a turn lands, not what the user switches from. A route that cannot be
    resolved here must not block leaving it: like main's agent-less ``--provider`` path, the
    pick then switches from the configured provider alone and resolves its own target.
    """
    from gateway.session_policy import profile_read_scope
    from hermes_cli.auth import AuthError
    with profile_read_scope(old, authority):
        config = old.config(authority)
        block = config.get('model') or {}
        try:
            model, runtime = authority.runner._resolve_session_agent_runtime(
                source=live.source, session_key=live.route, fallback=False)
        except AuthorityRefusal:  # also a ValueError, but a revoked launch key must go through _pick_source
            raise
        except (AuthError, ValueError) as exc:
            # A stopped local model server raises ValueError here. The session still has to be
            # able to leave that route (#146253).
            logger.debug("session model switch: current route unresolvable (%s); switching from "
                         "the configured provider instead", exc)
            return config, _Route(block.get('provider') or '', old.current_model(authority) or '',
                                  block.get('base_url') or '', '')
    return config, _Route(block.get('provider') or runtime.get('provider') or '', model or '',
                          runtime.get('base_url') or '', runtime.get('api_key') or '')


def _pick_source(authority, live, old, payload):
    """[CN-fork] P-244 / upstream #178605. A frozen chat may explicitly leave a revoked route.
    Resolve the pick from the owning profile alone, never the revoked URL, key or frozen catalog.
    The surviving secrets are for a successful rebind only, never the probe or a turn."""
    from gateway.session_policy import bound_route_holds
    from gateway.session_policy_credentials import recover_config_secrets
    from hermes_cli.runtime_provider_custom import named_custom_provider_config_path

    try:
        return (*_current_route(authority, live, old), None)
    except AuthorityRefusal as exc:
        target = (payload.get('provider') or '').strip()
        if (exc.reason != 'launch_credentials_unavailable' or old.ignore_user_config
                or target.lower() in ('', 'auto', 'custom')):
            raise
        frozen = old.config()
        config, model = {}, old.model
        if old.followed_sections:
            # A following chat can lose a launch-only slot on restart. Its profile is still live:
            # require a valid read of the same bound route and use ordinary recovery for its secrets.
            if not old.follows_profile or not old.credential_ref:
                raise
            profile = old.read_profile(authority)
            if profile is None:
                raise
            config, model = old.effective(authority, profile=profile)
            if not bound_route_holds(frozen.get('model'), frozen, config.get('model'), config):
                raise
        provider = (frozen.get('model') or {}).get('provider') or ''
        entry = named_custom_provider_config_path(provider, frozen)
        if (_provider_key_slug(target) == _provider_key_slug(provider)
                or (entry and named_custom_provider_config_path(target, frozen) == entry)):
            raise
        # Re-run the reference's home, profile and endpoint checks even when the launch key is gone too.
        remaining = recover_config_secrets(
            authority, old, leaving=not old.follows_profile) if old.config_secret_ref else {}
        if not getattr(remaining, 'dead_route', False) and old.credential_ref is None:
            raise
        return config, _Route(provider, model, '', ''), remaining


def _repair_reset(authority, prepared, old, current, config, report):
    """[CN-fork] P-209: a clean reset stays read-only. A stale marker must be retired atomically."""
    from gateway.route_guard.view import route_values
    from gateway.session_persistence import authority_persistence
    store = authority_persistence(authority)
    sid = prepared['snapshot']['receipt']['session_id']
    selected = route_values(current.model, config.get('model') or {}, config)
    row = store.sessions.get(sid)
    data = row.model_config
    frozen = json.loads(old.config_json)
    marker = (frozen.get('model') or {}).pop('selection_profile', None)
    if marker is not None:
        old = replace(old, config_json=json.dumps(frozen, sort_keys=True))
    if (marker is None and not data.get('composer_override_profile') and row.model == current.model
            and all(data.get(k) == v and (data.get('gateway_runtime') or {}).get(k) == v for k, v in selected.items())
            and not store.runtime.deferred_pick(sid)):
        return report
    return dict(prepared, policy=asdict(old), selected_route=selected, model_report=report, same_route=True)


def _resolution_detail(result, current, providers, resolution):
    """[CN-fork] P-241: scrub before AuthorityRefusal bounds the shared RPC/log detail."""
    # Early routing failures can mention settings before the switch resolves a key.
    # The compatibility list omits aliases and providers without a base URL.
    known = [current.api_key]
    entries = list(providers)
    model = resolution.get('model')
    for section in (resolution.get('providers'), resolution.get('model_aliases'),
                    model.get('aliases') if isinstance(model, dict) else None):
        if isinstance(section, dict):
            entries.extend(section.values())
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        known.append(entry.get('api_key'))
        headers = entry.get('extra_headers')
        if isinstance(headers, dict):
            known.extend(headers.values())
    return redact_switch_error(result.error_message, known).strip() or 'Check the model name, provider and credentials.'


def _resolve_pick(authority, old, config, current, payload, *, leaving=False):
    """[CN-fork] P-209: one provider, alias and transport resolver for preview and commit."""
    from gateway.route_guard.view import route_values
    from hermes_cli.config import get_compatible_custom_providers
    from hermes_cli.model_switch import switch_model
    resolution = config if old.follows_profile else _provider_resolution_config(
        authority, config, old.ignore_user_config)
    if leaving:
        from gateway.session_policy import bound_route_holds
        frozen = old.config()
        if bound_route_holds(frozen.get('model'), frozen, {'provider': payload['provider']}, resolution):
            raise AuthorityRefusal('launch_credentials_unavailable')
    providers = get_compatible_custom_providers(resolution)
    result = switch_model(raw_input=payload['model'], current_provider=current.provider,
                          current_model=current.model, current_base_url=current.base_url,
                          current_api_key=current.api_key, explicit_provider=payload.get('provider', ''),
                          is_global=False, user_providers=resolution.get('providers'),
                          custom_providers=providers)
    if not result.success:
        detail = _resolution_detail(result, current, providers, resolution)
        raise AuthorityRefusal('model_resolution_failed', detail=detail)
    selected = route_values(result.new_model, {'provider': result.target_provider, 'base_url': result.base_url,
                                               'api_mode': result.api_mode}, resolution)
    return resolution, result, selected


def preview_pick(authority, ref, payload):
    """Resolve off-loop without applying, confirming, or recording any provider credentials."""
    from gateway.route_guard.snapshot import snapshot
    from gateway.route_guard.view import pending_view
    from gateway.session_authorities import owner_scope
    from gateway.session_policy import policy_for_source, profile_read_scope
    live = authority.sessions.get(ref.session_id)
    old = policy_for_source(authority.runner, live.source) if live else None
    reset = is_model_reset(payload)
    if old is None:
        return None
    with owner_scope(authority), profile_read_scope(old, authority):
        route = snapshot(authority, ref, policy=old, deferred=None)
        config, current, remaining = _pick_source(authority, live, old, payload)
        target = _reset_payload(authority, old, current, config) if reset else payload
        try:
            values = route if 'status' in target else _resolve_pick(
                authority, old, config, current, target, leaving=remaining is not None)[2]
        except AuthorityRefusal as exc:
            if exc.reason != 'model_resolution_failed':
                raise
            # A currently unavailable target still gets a named refusal at the turn boundary.
            return snapshot(authority, ref, policy=old, deferred={'application_id': '', 'payload': payload})
        route['pending'] = pending_view(ref.session_id, values)
        return route


async def prepare_model(authority, live, payload, prepared, *, legacy_target=None):
    from gateway.session_policy import restore_policy, bind_launch_key, bound_route_holds
    from gateway.session_policy_credentials import recover_config_secrets
    from hermes_cli.model_switch import apply_model_selection
    # [CN-fork] P-209: a structured pick can never be a slash command.
    from gateway.route_guard.view import canonical_profile_target, route_values
    if '--provider' in payload['model'] or any(c.isspace() for c in payload['model']):
        raise AuthorityRefusal('invalid_params', field='payload.model', detail='model id must not contain flags or whitespace')
    old = restore_policy(prepared['snapshot']['receipt']['policy'])
    config, current, remaining = _pick_source(authority, live, old, payload)
    reset = is_model_reset(payload)
    if reset:
        payload = await asyncio.to_thread(_reset_payload, authority, old, current, config)
        if 'status' in payload:
            return await asyncio.to_thread(_repair_reset, authority, prepared, old, current, config, payload)
    resolution, result, selected = await asyncio.to_thread(
        _resolve_pick, authority, old, config, current, payload, leaving=remaining is not None)
    alias_credential = await asyncio.to_thread(_alias_credential, authority, result)
    if legacy_target is not None and selected != legacy_target:
        raise AuthorityRefusal('legacy_route_changed')
    active = route_values(current.model, config.get('model') or {}, config)
    same_route = active == selected
    refusal = None if reset or same_route else await _selection_guard_refusal(
        authority, live, payload, prepared['snapshot'], current, result)
    if refusal is not None:
        return refusal
    frozen = old.config()
    if remaining is not None:
        from gateway.session_policy_credentials import retire_dead_route
        remaining = retire_dead_route(frozen, remaining)
        for key in (*ROUTE_BOUND_KEYS, 'headers', 'extra_headers'):
            frozen['model'].pop(key, None)
    # The committed selection freezes the ONE picked endpoint (its key stays a private secret).
    provider_secrets, retired, moved = ({}, (), {}) if old.follows_profile else _freeze_selected_provider(
        resolution, frozen, result.target_provider)
    if old.follows_profile:
        # A following session switches FROM the profile's current route: measured from its creation
        # endpoint, a pick on the current one read as a route change and dropped its key_env pointer.
        followed = config.get('model') or {}
        # An inline key (or an alias key's pointer) authenticates the route it was picked on: once the
        # followed route moved, the same-route cleanup below would keep it for the new endpoint.
        held = bound_route_holds(frozen.get('model'), frozen, followed, config)
        # Every other route-bound key follows the profile's current route.
        kept = ('api_key', 'api', 'api_key_from') if held else ()
        route_keys = tuple(k for k in ROUTE_BOUND_KEYS if k not in kept)
        frozen['model'] = {k: v for k, v in (frozen.get('model') or {}).items() if k not in route_keys}
        # The profile's inline key and its private-secret pointer are not copied into the receipt:
        # its secrets stay at the profile's own path, never re-committed under this session.
        frozen['model'].update({k: followed[k] for k in route_keys
                                if k in followed and k not in ('api_key', 'api', 'api_key_from')})
    # The one selection shape config.yaml gets (#25106): api_mode follows the target, a context pin
    # and the endpoint-bound credential fields (inline key, key_env/api_key_env) drop on a route change.
    # Off-loop: the context-pin check can do cold-start disk I/O.
    frozen['model'] = await asyncio.to_thread(apply_model_selection, frozen.get('model'), result)
    if 'reasoning' in payload:
        # The level picked with the model lands in the same commit (as prepare_reasoning writes it).
        from gateway.session_policy import pin_reasoning_effort
        pin_reasoning_effort(frozen, payload['reasoning'], session=True)
    if old.follows_profile:
        # A committed /model holds while the profile still targets what it targets now (main's
        # composer_override_profile); a later profile edit supersedes it.
        from gateway.run import _load_gateway_config
        from gateway.session_persistence import authority_persistence
        from gateway.session_policy import present_sections
        home = authority_persistence(authority).scope.profile_dir
        live = await asyncio.to_thread(lambda: _load_gateway_config(home / 'config.yaml'))
        profile = present_sections(live)
        if legacy_target is not None:
            from gateway.route_guard.snapshot import legacy_candidate, deferred_pick
            from gateway.route_guard.legacy import validated_target
            store = authority_persistence(authority)
            sid = prepared['snapshot']['receipt']['session_id']
            candidate = legacy_candidate(old, store.sessions.get(sid), store, profile, deferred_pick(store, sid))
            if not candidate or validated_target(candidate, profile) != legacy_target:
                raise AuthorityRefusal('legacy_route_changed')
        if reset:
            frozen['model'].pop('selection_profile', None)
        else:
            frozen['model']['selection_profile'] = list(canonical_profile_target(profile))
    # A direct alias's own credential is part of the selection (never ``result.api_key``, which the
    # switch resolved for its probe): its env pointer is committed and re-read every turn; a literal
    # key is a private config secret at the alias entry's own path (what a restarted owner re-reads)
    # and the receipt keeps only a pointer to it, which config() projects into ``model.api_key``.
    key_env, source, alias_key = alias_credential
    key_env = key_env or _selected_provider_key_env(resolution, result.target_provider)
    if key_env:
        frozen['model']['key_env'] = key_env
    if source:
        frozen['model'].update(api_key=None, api_key_from=list(source))
    elif 'api_key' not in frozen['model']:
        frozen['model'].pop('api_key_from', None)
    # Creation identity (request_json) remains immutable; runtime selection lives in the policy.
    policy = replace(old, model=result.new_model, config_json=json.dumps(frozen))
    secrets = remaining
    if secrets is None:
        secrets = recover_config_secrets(authority, old) if old.config_secret_ref else {}
    # The picked entry's private subtree is replaced whole: a key or header its current declaration
    # withdrew must not follow it to the new endpoint.
    # An unrelated entry the pick displaced carries its own secrets to its new index.
    secrets = {moved.get(path[:2], path[:2]) + path[2:]: value for path, value in secrets.items()}
    secrets = {path: value for path, value in secrets.items() if path[:2] not in retired}
    secrets.update(provider_secrets)
    # A cleared field's private value must not be re-hydrated into the new route by config().
    secrets = {path: value for path, value in secrets.items()
               if not (len(path) == 2 and path[0] == 'model' and path[1] not in frozen['model'])}
    if source:
        secrets.pop(('model', 'api_key'), None)
        secrets[source] = alias_key
    key = _selected_launch_key(authority, old, config, frozen, leaving=remaining is not None)
    if key is None:
        policy = replace(policy, credential_ref=None)
    policy = bind_launch_key(authority, prepared['snapshot']['receipt']['session_id'], policy, key,
                             config_secrets=secrets)
    return dict(prepared, policy=asdict(policy), selected_route=selected, same_route=same_route)


def _selected_launch_key(authority, old, config, frozen, *, leaving):
    """A launch key survives only if both the current and selected route still match its binding.
    Check the resolved destination before reading a launch-only slot lost on restart."""
    from gateway.session_policy import bound_route_holds, route_launch_key
    if leaving:
        bound = old.config()
        if bound_route_holds(bound.get('model'), bound, frozen['model'], frozen):
            raise AuthorityRefusal('launch_credentials_unavailable')
        return None
    if not old.credential_ref or not bound_route_holds(config.get('model'), config, frozen['model'], config):
        return None
    return route_launch_key(authority, old, config)


def is_model_reset(payload):
    """``/model reset`` as a ``model`` mutation; with any other selection field it is refused, as on
    every surface (``parse_model_switch_args``)."""
    from hermes_cli.model_switch import (
        MODEL_SWITCH_ERR_RESET_WITH_FLAGS, MODEL_SWITCH_ERROR_TEXT, MODEL_SWITCH_RESET_TOKEN)
    if payload['model'].strip().lower() != MODEL_SWITCH_RESET_TOKEN:
        return False
    if set(payload) - {'model', 'confirm'}:
        raise AuthorityRefusal('invalid_params', field='payload',
                                detail=MODEL_SWITCH_ERROR_TEXT[MODEL_SWITCH_ERR_RESET_WITH_FLAGS])
    return True


def configured_default(authority):
    """``(model, provider)`` the owning profile's config.yaml names now (``auto`` reads as no provider)."""
    from gateway.session_policy import profile_config
    return _profile_default(profile_config(authority))


def _profile_default(profile):
    from gateway.run import _resolve_gateway_model
    block = profile.get('model')
    if not block:
        return '', ''
    provider = str(block.get('provider') or '') if isinstance(block, dict) else ''
    return _resolve_gateway_model(profile), '' if provider.lower() == 'auto' else provider


def _reset_payload(authority, old, current, config):
    """``/model reset``: the pick becomes the owning profile's configured model, read fresh, so the
    session runs (and, when following, keeps following) its profile again; history is kept. Returns a
    ``noop`` report when the session already runs that model. A safe-mode session never read the
    profile, so it has no configured default to return to."""
    from agent.i18n import t
    from gateway.route_guard.view import route_values
    from gateway.session_policy import profile_config
    profile = {} if old.ignore_user_config else profile_config(authority)
    model, provider = _profile_default(profile)
    if not model:
        raise AuthorityRefusal('invalid_params', field='payload.model', detail=t('cli.model.reset_no_default'))
    # [CN-fork] P-209: compare the transport as well as the id before taking the no-op path.
    selected = route_values(current.model, config.get('model') or {}, config)
    target = route_values(model, profile.get('model') or {}, profile)
    if model == current.model and (not provider or selected == target):
        return {'status': 'noop', 'model': model, 'note': t('cli.model.reset_none', model=model)}
    return {'model': model, **({'provider': provider} if provider else {})}


def _provider_resolution_config(authority, config, bypass=False):
    """*config* with the owning profile's CURRENT named providers over its frozen ones, used only to
    resolve and freeze a pick. Reads this owner's own config.yaml (never another profile's); a
    frozen entry the profile no longer declares stays resolvable. A session that bypasses the
    profile (``ignore_user_config``, implied by safe mode) resolves only its own frozen config.
    ``${VAR}`` refs expand against the profile's CURRENT ``.env``, not the daemon's start env."""
    from gateway.session_local import load_profile_config
    from gateway.session_persistence import authority_persistence
    if bypass:
        return config
    current = load_profile_config(authority_persistence(authority).scope.profile_dir)
    return with_provider_catalog(config, current)


def with_provider_catalog(config, current):
    # [CN-fork] P-209: queued and committed picks resolve against the same provider catalog.
    if not isinstance(current, dict):
        return config
    resolved = dict(config)
    frozen_providers, current_providers = config.get('providers'), current.get('providers')
    if isinstance(frozen_providers, dict) or isinstance(current_providers, dict):
        current_providers = current_providers if isinstance(current_providers, dict) else {}
        slugs = {_provider_key_slug(key) for key in current_providers}
        # A respelled key is the same provider: the profile's spelling replaces the frozen one.
        resolved['providers'] = {**{key: entry for key, entry in (
            frozen_providers if isinstance(frozen_providers, dict) else {}).items()
            if _provider_key_slug(key) not in slugs}, **current_providers}
    frozen_custom, current_custom = config.get('custom_providers'), current.get('custom_providers')
    if isinstance(frozen_custom, list) or isinstance(current_custom, list):
        current_custom = list(current_custom) if isinstance(current_custom, list) else []
        names = {_custom_provider_name(entry) for entry in current_custom if isinstance(entry, dict)}
        # Current entries keep their profile positions (the path cold recovery re-reads).
        resolved['custom_providers'] = current_custom + [
            entry for entry in (frozen_custom if isinstance(frozen_custom, list) else [])
            if not isinstance(entry, dict) or _custom_provider_name(entry) not in names]
        resolved['_profile_custom_count'] = len(current_custom)
    return resolved


def _custom_provider_name(entry):
    """The runtime's canonical identity: ``My Provider`` and ``my-provider`` are one provider."""
    from hermes_cli.providers import custom_provider_slug
    return custom_provider_slug(str(entry.get('name') or ''), str(entry.get('provider_key') or ''))


def _selected_provider_key_env(config, provider):
    """Return a selected ``providers.<slug>`` credential pointer, never its secret value."""
    providers = config.get('providers')
    entry = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return None
    return str(entry.get('key_env') or entry.get('api_key_env') or '').strip() or None


def _freeze_selected_provider(config, frozen, provider):
    """Copy only the picked named provider's declaration into the frozen session route.

    The next turn resolves from the session's own configuration, not a later profile edit. Private
    fields move to the policy's secret store, as policy creation does; nothing else moves. Returns
    ``(secrets, retired)``: the entry's private values and every ``(section, key)`` whose previous
    private subtree they replace, plus ``moved``: ``{old (section, index): new}`` for an unrelated entry
    the pick displaced. A legacy entry from the profile is frozen at its profile index (the path cold
    recovery re-reads); an equivalent earlier spelling is blanked, never left to win.
    """
    from copy import deepcopy
    from gateway.session_policy import _extract_config_secrets
    from hermes_cli.runtime_provider_custom import named_custom_provider_config_path
    path = named_custom_provider_config_path(provider, config)
    if path is None:
        return {}, (), {}
    section, index = path
    entries = config.get(section)
    if not isinstance(entries, (dict, list)) or not isinstance(entries[index], dict):
        return {}, (), {}
    copied = deepcopy(entries[index])
    retired, moved = {(section, index)}, {}
    if section == 'providers':
        previous = frozen.get(section) if isinstance(frozen.get(section), dict) else {}
        stale = {key for key in previous if _provider_key_slug(key) == _provider_key_slug(index)}
        frozen[section] = {**{k: v for k, v in previous.items() if k not in stale}, index: copied}
        retired |= {(section, key) for key in stale}
    else:
        frozen_entries = list(frozen.get(section) or [])
        name = _custom_provider_name(copied)
        same = [i for i, entry in enumerate(frozen_entries)
                if isinstance(entry, dict) and _custom_provider_name(entry) == name]
        if index >= config.get('_profile_custom_count', len(entries)):
            index = same[0]  # a frozen-only entry stays where it is
        frozen_entries += [{}] * (index + 1 - len(frozen_entries))
        displaced = frozen_entries[index]
        if isinstance(displaced, dict) and displaced and _custom_provider_name(displaced) != name:
            moved[(section, index)] = (section, len(frozen_entries))
            frozen_entries.append(displaced)  # still resolvable by name, with its own secrets
        for i in same:
            frozen_entries[i] = {}
        frozen_entries[index] = copied
        retired |= {(section, i) for i in same} | {(section, index)}
        frozen[section] = frozen_entries
    secrets = {}
    _extract_config_secrets(frozen[section][index], secrets, (section, index))
    return secrets, retired, moved


def _provider_key_slug(key):
    """A ``providers:`` key's canonical identity: ``Review Prov`` and ``review-prov`` are one."""
    from hermes_cli.providers import custom_provider_slug
    return custom_provider_slug('', str(key))


def _alias_credential(authority, result):
    """``(key_env, source_path, literal_key)`` the direct alias a switch resolved declares for its own
    endpoint, read from THIS owner's config.yaml: the file a restarted owner re-reads, never the
    process-global alias cache another served profile may refill after the switch. A raw
    ``api_key: "${VAR}"`` is the pointer ``VAR``; ``(None, None, None)`` when it declares none."""
    from gateway.run import _load_gateway_config
    from gateway.session_persistence import authority_persistence
    from hermes_cli.config import _env_ref_var_name, read_user_config_raw
    name = result.resolved_via_alias if result.success else ''
    path = authority_persistence(authority).scope.profile_dir / 'config.yaml'
    raw = read_user_config_raw(path) if name else {}
    for section in (('model_aliases',), ('model', 'aliases')):
        model = raw.get('model')  # `model: name` (a scalar) is valid config and declares no aliases
        entries = raw.get(section[0]) if len(section) == 1 else (model.get('aliases') if isinstance(model, dict) else None)
        for written, entry in (entries.items() if isinstance(entries, dict) else ()):
            if not isinstance(entry, dict) or not entry.get('model') or str(written).strip().lower() != name:
                continue
            key = str(entry.get('api_key') or '').strip()
            pointer = _env_ref_var_name(key[2:-1]) if key.startswith('${') and key.endswith('}') else None
            if pointer:
                return pointer, None, None
            if not key:
                return str(entry.get('key_env') or '').strip() or None, None, None
            value = _load_gateway_config(path)
            for part in (*section, written, 'api_key'):
                value = value.get(part) if isinstance(value, dict) else None
            if not value:
                raise AuthorityRefusal('model_resolution_failed', detail=(
                    'Model alias API key is missing or could not be loaded. Check its api_key in config.yaml.'))
            return None, (*section, written, 'api_key'), value
    return None, None, None


def _persisted_selection_context(authority, snapshot, current):
    from agent.usage_anchor import persisted_anchor_tokens
    from gateway.session_persistence import authority_persistence
    from hermes_cli.model_selection_guards import SelectionContext
    target = snapshot.get('target') or snapshot['receipt']['session_id']
    store = authority_persistence(authority)
    history = [m.as_openai_message() for m in store.messages.read_conversation(target)]
    tokens = persisted_anchor_tokens(store, target, history, persistence=store)
    return SelectionContext(context_tokens=tokens, current_model=current.model or None) if tokens else None


async def _selection_guard_refusal(authority, live, payload, snapshot, current, result):
    """The shared selection-guard registry (cost, data-policy, large-context switch) runs before the
    commit. A flagged target is refused with ``status: confirmation_required`` and a ``confirm``
    token bound to the resolved target, the selection it replaces and the session revision; nothing
    is written. Only that exact token in ``payload['confirm']`` applies it: a stale or foreign
    token (target re-resolved elsewhere, another switch landed, a turn settled) gets a fresh
    refusal, never a silent apply."""
    import hashlib
    from hermes_cli.model_selection_guards import combined_message, selection_context_for_agent, selection_warnings
    from hermes_cli.route_identity import normalize_route_base_url
    lookup = (getattr(authority.runner, '_resident_agent_for', None)
              or getattr(authority.runner, '_cached_agent_for', None))
    agent = lookup(live.route) if live is not None and callable(lookup) else None
    context = selection_context_for_agent(agent)
    if context is None:
        # No resident agent (evicted by the previous switch, or an owner restart): the session's
        # persisted usage anchor still measures the context at stake, so the large-context guard
        # does not go quiet on exactly the switch that follows another one.
        context = await asyncio.to_thread(_persisted_selection_context, authority, snapshot, current)
    # Off-loop: read result.model_info + local models.dev cache/snapshot only ([CN-fork] P-211 / P-028).
    warnings = await asyncio.to_thread(
        selection_warnings, result.new_model, provider=result.target_provider,
        base_url=result.base_url or current.base_url, api_key=switch_probe_key(result, current.api_key, current.base_url),
        model_info=result.model_info, selection_context=context, allow_network=False)
    if not warnings:
        return None
    binding = {'target': [result.new_model, result.target_provider, normalize_route_base_url(result.base_url),
                          result.api_mode or ''],
               'current': [current.model, current.provider, normalize_route_base_url(current.base_url)],
               'session': [snapshot['target'], snapshot['target_revision']],
               'guards': sorted(w.kind for w in warnings)}
    token = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    if payload.get('confirm') == token:
        return None
    # A fresh dict: the prepared snapshot carries the frozen policy and never leaves the owner. No
    # ``model`` key: a client that predates the exchange must not paint the target as applied.
    return {'status': 'confirmation_required', 'confirm_required': True, 'confirm': token,
            'target_model': result.new_model, 'target_provider': result.target_provider,
            'confirm_message': combined_message(warnings),
            'warnings': [{'kind': w.kind, 'title': w.title, 'message': w.message,
                          'details': dict(w.details)} for w in warnings]}
