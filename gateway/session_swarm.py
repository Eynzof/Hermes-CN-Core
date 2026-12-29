"""Swarm preferences of one gateway conversation, including before its first agent build."""
from __future__ import annotations

import asyncio

from agent.swarm_mode import (
    SwarmLevel, SwarmMode, SwarmTrigger, default_swarm_level, normalize_swarm_level, parse_swarm_command,
)
from hermes_state_runtime import RuntimeStoreError


def session_swarm_level(state, policy, agent=None):
    override = getattr(state.conversation, 'swarm_mode', None) if state is not None else None
    mode = override or getattr(agent, 'swarm_mode', None)
    if isinstance(mode, SwarmMode):
        return mode.level_name()
    return default_swarm_level(policy.config()) if policy is not None else 'off'


def _set_override(runner, route, level, *, task=False, authority=None, live=None):
    # Replacing a one-shot while the old turn exits must not clear a new manual choice.
    mode = SwarmMode(level, SwarmTrigger.TASK if task else SwarmTrigger.MANUAL)
    runner._session_state(route).conversation.swarm_mode = mode
    if live is not None:
        from gateway.session_contract import SessionRef
        sid = live.source.chat_id
        agent = authority.agent(SessionRef(authority.profile_id, sid))
        if agent is not None:
            agent.swarm_mode = mode
        live.event_stream.publish(sid, {'swarm_mode': mode.level_name()}, event_type='session.info')


def bind_turn_swarm(runner, ctx, agent):
    """A rebuild must keep the override. A conversation reset drops it with ConversationState."""
    peek = getattr(runner, '_peek_session_state', None)
    state = peek(ctx.session_key) if peek else None
    if state is None:
        return
    mode = state.conversation.swarm_mode
    if mode is None:
        # Reusing an agent after a conversation boundary also clears the previous pin.
        mode = SwarmMode(SwarmLevel(default_swarm_level(ctx.user_config or {})))
    agent.swarm_mode = mode


def swarm_command(runner, event, source, route):
    from gateway.config import Platform
    from gateway.session_authorities import require_active_authority
    from gateway.session_policy import policy_for_source

    name = 'zerg' if event.get_command() == 'zerg' else 'swarm'
    # Preserve punctuation in task text. get_command_args normalizes dashes as CLI flags.
    parts = event._command_text().split(maxsplit=1)
    level, prompt = parse_swarm_command(name, parts[1] if len(parts) > 1 else '')
    authority = live = None
    if source.platform == Platform.LOCAL:
        authority = require_active_authority(runner)
        live = authority.sessions.get(source.chat_id)
        if live is None or live.source is not source or live.route != route:
            raise RuntimeStoreError('permission_denied')
    if level is not None:
        _set_override(runner, route, level, task=bool(prompt), authority=authority, live=live)
    if prompt:
        # Local clients submit the send directive with their own durable input id.
        event.text = prompt
        return False, None
    state = runner._peek_session_state(route)
    if live is None and (state is None or state.conversation.swarm_mode is None):
        from hermes_cli.config import load_config_readonly
        value = default_swarm_level(load_config_readonly())
    else:
        value = session_swarm_level(state, policy_for_source(runner, source))
    return True, f'Swarm mode: {value}'


async def set_swarm_config(connection, ref, params):
    from gateway.session_tui_config import _authorize_write, _write_profile_config

    _authorize_write(connection, ref, params)
    scope = params.get('scope') or 'session'
    if (scope not in ('session', 'global') or (scope == 'session' and not ref.session_id)
            or set(params) - {'key', 'value', 'session_id', 'profile', 'scope'}):
        raise RuntimeStoreError('invalid_params')
    level = normalize_swarm_level(params.get('value'))
    if level is None:
        error = RuntimeStoreError('invalid_params', field='value', detail='Expected off, swarm or zerg')
        error.wire_code = 4002
        raise error
    authority = connection.authority
    if scope == 'global':
        def write(cfg):
            if not isinstance(cfg.get('swarm'), dict):
                cfg['swarm'] = {}
            cfg['swarm']['default_mode'] = level
            return None, {'swarm.default_mode'}
        await asyncio.to_thread(_write_profile_config, connection, write)
    else:
        from gateway.session_local import authorize_local_source
        authority.authorize(connection.actor, ref, 'session:control')
        live = authority.sessions[ref.session_id]
        if live.source is None or not authorize_local_source(authority.runner, live.source):
            raise RuntimeStoreError('permission_denied')
        _set_override(authority.runner, live.route, SwarmLevel(level), authority=authority, live=live)
    return {'key': 'swarm_mode', 'value': level, 'scope': scope}
