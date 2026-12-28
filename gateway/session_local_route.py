"""``-m <alias | provider:model | provider/model>`` at ``session.create``, resolved by the owner."""
from __future__ import annotations


def resolve_launch_route(params: dict, config: dict) -> dict:
    """Return ``params`` with an explicit launch model decoded the way every other startup path does.

    The client sends the raw ``-m`` string; the authority owns the profile whose ``model_aliases:``
    / ``providers:`` define it. Unresolved, the alias name becomes the model sent to the profile
    DEFAULT provider, and the alias's own endpoint/key are never used (#103933/#107191/#109440).
    Same owner as HermesCLI / oneshot / the TUI factory: ``resolve_startup_model_route``. A plain
    model id (no alias, no qualifier) is returned untouched; explicit ``--base-url``/``--api-key``
    launches already carry their route.
    """
    # [CN-fork] P-209: validate before launch alias expansion strips surrounding whitespace.
    from gateway.session_policy import validate_launch_model
    if 'model' not in params:
        return params
    model = params['model']
    validate_launch_model(model)
    if 'base_url' in params or 'api_key' in params:
        return params
    from hermes_cli.model_switch import resolve_startup_model_route
    model_cfg = config.get('model')
    if not isinstance(model_cfg, dict):
        model_cfg = {}
    explicit_provider = str(params.get('provider') or '').strip()
    route = resolve_startup_model_route(
        model, explicit_provider=explicit_provider,
        current_provider=(explicit_provider or str(model_cfg.get('provider') or '')).strip().lower(),
        user_providers=config.get('providers'), custom_providers=config.get('custom_providers'),
        alias_config=config)  # this snapshot's aliases, not a cache keyed on config.yaml alone
    if route is None:
        return params
    resolved = dict(params, model=route.model)
    if route.provider:
        resolved['provider'] = route.provider
    if route.base_url:
        resolved['base_url'] = route.base_url
    if route.api_key:
        # An alias key is a launch key: authority memory only, revoked by restart (bind_launch_key).
        resolved['api_key'] = route.api_key
    return resolved


def guard_launch_route(policy, config, params):
    """[CN-fork] P-209: a protected override needs the existing session.mutate confirmation exchange."""
    from gateway.route_guard.view import canonical_profile_target, route_values
    from hermes_cli.model_selection_guards import selection_warnings
    from persistence.core.errors import AuthorityRefusal

    if config is None or not {"model", "provider", "base_url"}.intersection(params):
        return
    frozen = policy.config()
    selected = route_values(policy.model, frozen.get("model"), frozen)
    default = route_values(canonical_profile_target(config)[0], config.get("model"), config)
    if not selected["model"] or selected == default:
        return
    warnings = selection_warnings(selected["model"], provider=selected["provider"],
                                  base_url=selected["base_url"], allow_network=False)
    if warnings:
        raise AuthorityRefusal("confirmation_required", field="model",
                               detail="Create with the profile default, then confirm this selection via session.mutate.")


def entry_default_model(params: dict, config: dict) -> str:
    """The model a ``--provider <entry>`` pick without ``-m`` runs: that entry's own default model, as the
    classic CLI resolves it (#86978), since the profile default was chosen for another endpoint. ``''`` for
    no pick, a typed model, no configured entry or an entry without a default (the profile default stands)."""
    provider = params.get('provider')
    if 'model' in params or not isinstance(provider, str) or not provider.strip():
        return ''
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider
    entry = _get_named_custom_provider(provider.strip(), config=config, resolve_credentials=False)
    return str((entry or {}).get('model') or '').strip()
