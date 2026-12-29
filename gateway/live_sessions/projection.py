"""Public IM prompt fields and the bounded prefix at a viewer's join cursor."""
from __future__ import annotations

from contextlib import nullcontext

from gateway.config import Platform
from gateway.session_context import NON_MESSAGING_SESSION_SURFACES

_PROMPT_CHARS = 2048
_TOOL_LIMIT = 16


def surface_mode(live):
    platform = getattr(live.source, 'platform', None)
    from gateway.session_detached import detached_route_of
    if detached_route_of(live.source) is not None:
        return 'detached'
    if platform == Platform.LOCAL:
        return 'local'
    if getattr(platform, 'value', '') not in NON_MESSAGING_SESSION_SURFACES:
        return 'live_im'
    return 'read_only'


def im_display(payload):
    """Only the public text of a native human input. Never serialize its connector envelope."""
    native = payload.get('native_text_v1')
    if (not native or native.get('automation') or (payload.get('display_v1') or {}).get('kind') == 'hidden'):
        return {}
    text = payload.get('text') or native.get('event', {}).get('text') or ''
    return {'display_text': text[:_PROMPT_CHARS], 'display_truncated': len(text) > _PROMPT_CHARS}


def active_turn(events, generation):
    """Read together with subscription membership and last_sequence under the stream lock."""
    cursor = events.turn_segments
    if generation is None or cursor is None or cursor[0] != generation:
        return None
    turn = cursor[1]
    tools = events.active_tools(generation, _TOOL_LIMIT)
    return {'turn_id': turn.turn_id, 'attempt': turn.attempt or 1, 'segment': turn.segment,
            'offset': turn.offset, 'text': turn.prefix, 'truncated': turn.truncated,
            'admission_id': events.execution.get('admission_id'), 'tools': tools}


def desktop_viewing(live):
    """A profile watch, API observer or a phone viewing its own input is not a desktop view."""
    if live is None:
        return False
    for transport in live.event_stream.fanout.transports():
        identity = getattr(transport, 'client_identity', None) or {}
        if getattr(transport, 'desktop_local', False) is True or identity.get('kind') in ('desktop', 'webapp'):
            return True
        # Older CN Desktop sends only server_requests. Its ticket is host scoped.
        grant = getattr(transport, 'auth_identity', None) or {}
        if not identity and grant.get('profile_scope') == 'host':
            return True
    return False


def observe_delta(turn, events, text, observer):
    """Join and prefix advancement must be atomic: a late viewer sees a chunk exactly once."""
    payload = {'text': text, 'attempt': observer.attempt}
    authority, sid, generation = turn._approval_owner
    with getattr(events, 'lock', nullcontext()):
        cursor = getattr(events, 'turn_segments', None)
        buffered = (cursor is not None and cursor[0] == generation and cursor[1].keep_prefix
                    and authority.executing.get(sid) == generation)
        published = False
        if events.has_subscribers():
            published = turn._publish_execution('message.delta', payload)
        elif buffered:
            cursor[1].delta(text, observer.attempt)
        # Even the last subscriber can overflow while we publish. A buffered prefix
        # still needs a new attempt on retry. Neither outcome is delivery to chat.
        if buffered or published:
            observer.mark_projected()
