"""Swarm preferences of one gateway conversation, including before its first agent build."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext

from agent.swarm_mode import (
    SwarmLevel, SwarmMode, SwarmTrigger, default_swarm_level, normalize_swarm_level, parse_swarm_command,
    swarm_status_text,
)
from persistence.core.errors import AuthorityRefusal


class _InvalidSwarmLevel(AuthorityRefusal):
    wire_code = 4002


def _mode(state):
    # A session used only for model selection may have neither swarm field.
    conversation = getattr(state, 'conversation', None)
    return getattr(conversation, 'swarm_mode', None) or getattr(conversation, 'swarm_default', None)


def session_swarm_level(state, policy, agent=None):
    mode = _mode(state) or getattr(agent, 'swarm_mode', None)
    if isinstance(mode, SwarmMode):
        return mode.level_name()
    return default_swarm_level(policy.config()) if policy is not None else 'off'


def _publish_level(authority, sid, live, mode, *, default=False):
    from gateway.session_contract import SessionRef

    # Serialize with the turn-end callback. A delayed off must never follow a newer choice.
    with live.event_stream.lock:
        conversation = authority.runner._session_state(live.route).conversation
        if default:
            if getattr(conversation, 'swarm_mode', None) is not None:
                return
            conversation.swarm_default = mode
        else:
            conversation.swarm_mode = mode
        agent = authority.agent(SessionRef(authority.profile_id, sid))
        if agent is not None:
            agent.swarm_mode = mode
            agent._swarm_mode_changed = None
        live.event_stream.publish(sid, {'swarm_mode': mode.level_name()}, event_type='session.info')


def bind_turn_swarm(runner, ctx, agent, owner):
    """Keep the mode across agent rebuilds and notify the exact local session on task exit."""
    from gateway.config import Platform

    agent._swarm_mode_changed = None
    peek = getattr(runner, '_peek_session_state', None)
    if peek is None:
        return
    state = peek(ctx.session_key)
    if state is None:
        return
    live = None
    if owner is not None and ctx.source.platform == Platform.LOCAL:
        authority, sid, _generation = owner
        live = authority.sessions.get(sid)
    # Local execution can have an owner without an attached event stream.
    stream = getattr(live, 'event_stream', None)
    with stream.lock if stream is not None else nullcontext():
        mode = _mode(state) or SwarmMode(SwarmLevel(default_swarm_level(ctx.user_config or {})))
        agent.swarm_mode = mode
        if stream is None or not mode.should_auto_exit:
            return
        route = ctx.session_key

        def settled():
            with stream.lock:
                if agent._swarm_mode_changed is not settled:
                    return
                agent._swarm_mode_changed = None
                if (authority.sessions.get(sid) is live and live.event_stream is stream and live.route == route
                        and peek(route) is state and getattr(state.conversation, 'swarm_mode', None) is mode
                        and not mode.is_active):
                    stream.publish(sid, {'swarm_mode': 'off'}, event_type='session.info')

        agent._swarm_mode_changed = settled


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
            raise AuthorityRefusal('permission_denied')
    if level is not None:
        mode = SwarmMode(level, SwarmTrigger.TASK if prompt else SwarmTrigger.MANUAL)
        if live is None:
            runner._session_state(route).conversation.swarm_mode = mode
        else:
            _publish_level(authority, source.chat_id, live, mode)
    if prompt:
        # Local clients submit the send directive with their own durable input id.
        event.text = prompt
        return False, None
    state = runner._peek_session_state(route)
    if live is None and _mode(state) is None:
        from hermes_cli.config import load_config_readonly
        value = default_swarm_level(load_config_readonly())
    else:
        value = session_swarm_level(state, policy_for_source(runner, source))
    return True, swarm_status_text(value)


async def set_swarm_config(connection, ref, params):
    from gateway.session_tui_config import _authorize_write, _write_profile_config

    _authorize_write(connection, ref, params)
    scope = params.get('scope') or 'session'
    if (scope not in ('session', 'global') or (scope == 'session' and not ref.session_id)
            or set(params) - {'key', 'value', 'session_id', 'profile', 'scope'}):
        raise AuthorityRefusal('invalid_params')
    level = normalize_swarm_level(params.get('value'))
    if level is None:
        raise _InvalidSwarmLevel('invalid_params', field='value', detail='Expected off, swarm or zerg')
    authority = connection.authority
    if scope == 'global':
        def write(cfg):
            if not isinstance(cfg.get('swarm'), dict):
                cfg['swarm'] = {}
            cfg['swarm']['default_mode'] = level
            return None, {'swarm.default_mode'}
        await asyncio.to_thread(_write_profile_config, connection, write)
        for sid, live in list(authority.sessions.items()):
            if live.source is not None and not live.detached:
                _publish_level(authority, sid, live, SwarmMode(SwarmLevel(level)), default=True)
    else:
        from gateway.session_local import authorize_local_source
        authority.authorize(connection.actor, ref, 'session:control')
        live = authority.sessions[ref.session_id]
        if live.source is None or not authorize_local_source(authority.runner, live.source):
            raise AuthorityRefusal('permission_denied')
        _publish_level(authority, ref.session_id, live, SwarmMode(SwarmLevel(level)))
    return {'key': 'swarm_mode', 'value': level, 'scope': scope}
