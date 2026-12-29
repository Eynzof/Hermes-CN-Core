"""Connection-owned sidebar subscriptions. A watch never joins a transcript fanout."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from gateway.session_authorities import served_profile_name
from gateway.session_live_listing import _readable
from persistence.conversation.sessions import INTERNAL_LISTING_SOURCES
from persistence.core.errors import AuthorityRefusal

if TYPE_CHECKING:
    from gateway.session_controls import AuthorityConnection

logger = logging.getLogger(__name__)
_MAX_SEQ = (1 << 53) - 1  # JavaScript's largest exact integer


def _host(authority):
    registry = getattr(getattr(authority, 'runner', None), 'session_authorities', None)
    return registry if registry is not None else authority


def _require_read(connection):
    if not connection.host_scoped or 'session:read' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    authority = connection.authority
    if connection.actor.profile_id != authority.profile_id:
        raise AuthorityRefusal('profile_mismatch')
    if authority.retiring or authority.retired:
        raise AuthorityRefusal('runtime_retired')


def _visible(authority, peer, sid, live):
    if (peer.authority is not authority or authority.sessions.get(sid) is not live
            or live.source is None or not _readable(authority, peer.actor, sid)):
        return False
    # Match active_list's internal-source exclusion without a per-notice database read.
    from gateway.session_policy import policy_for_source
    policy = policy_for_source(authority.runner, live.source)
    return getattr(policy, 'source', None) not in INTERNAL_LISTING_SOURCES


def _target(connection, name):
    peer = connection._sibling_for(name) or connection
    _require_read(peer)
    return peer


@dataclass(eq=False)
class Watch:
    connection: AuthorityConnection
    profile: str | None
    loop: asyncio.AbstractEventLoop
    seq: int = 0

    def send(self, authority, sid, live, state):
        connection = self.connection
        if getattr(connection, 'activity_watch', None) is not self:
            return  # the socket closed, unsubscribed or replaced this watch before the loop ran
        try:
            _require_read(connection)
            name = served_profile_name(authority.profile_id)
            if self.profile is not None and self.profile != name:
                return
            # Re-resolve after every hot serve. A retired authority and its replacement can
            # briefly have the same name and session id. Never authorize one against the other.
            peer = _target(connection, name)
            if not _visible(authority, peer, sid, live):
                return
            self.seq = self.seq % _MAX_SEQ + 1
            payload = {'seq': self.seq, 'profile': name, 'items': [{'target_session_id': sid, 'state': state}]}
            from tui_gateway.event_envelope import activity_frame
            if connection.transport.write(activity_frame(payload)) is False:
                close(connection)
        except AuthorityRefusal:
            return
        except Exception:  # health: allow BLE001 -- a failed socket must not abort another viewer's transition
            logger.debug('Sidebar subscription write failed', exc_info=True)
            close(connection)


def close(connection):
    watch = getattr(connection, 'activity_watch', None)
    if watch is not None:
        connection.activity_watch = None
        host = _host(connection.authority)
        host.activity_watchers = tuple(w for w in host.activity_watchers if w is not watch)


async def watch(connection, ref, params):
    _require_read(connection)
    if 'profiles' in params:
        if params != {'profiles': 'all'}:
            raise AuthorityRefusal('invalid_params')
        profile = None
    else:
        profile = params.get('profile', served_profile_name(connection.authority.profile_id))
        if not isinstance(profile, str) or not profile:
            raise AuthorityRefusal('invalid_params')
        profile = served_profile_name(_target(connection, profile).authority.profile_id)
    close(connection)
    host = _host(connection.authority)
    current = connection.activity_watch = Watch(connection, profile, asyncio.get_running_loop())
    # Immutable snapshot for publishers on worker threads. The owner loop alone edits it.
    host.activity_watchers = (*getattr(host, 'activity_watchers', ()), current)
    return {'watching': True, 'seq': 0}


async def unwatch(connection, ref, params):
    _require_read(connection)
    close(connection)
    return {'watching': False}


def transition(authority, sid, live, state):
    """Called under the event lock. Only enqueue work here, never read a store or write a socket."""
    events = live.event_stream
    if events.activity_state == state:
        return
    events.activity_state = state
    for watch in getattr(_host(authority), 'activity_watchers', ()):
        try:
            watch.loop.call_soon_threadsafe(watch.send, authority, sid, live, state)
        except RuntimeError:  # loop already closed during shutdown
            logger.debug('Sidebar watch loop closed')


def route_changed(authority, sid, live):
    with live.event_stream.lock:
        # A chat can move while this turn still runs or waits for an answer.
        if live.event_stream.activity is not None:
            return
        transition(authority, sid, live, 'detached' if live.detached else 'idle')


class TurnActivity:
    """One execution's state. An unrelated queued cancellation also publishes message.complete."""

    def __init__(self, authority, sid, live, row):
        self.authority, self.sid, self.live = authority, sid, live
        self.admission_id = row['admission_id']
        self.transcript_mark = row.get('transcript_mark')
        self.requests = set()

    def update(self, kind, payload, admission_id):
        if kind == 'message.complete':
            if admission_id == self.admission_id:
                self.live.event_stream.activity = None
                route_changed(self.authority, self.sid, self.live)
            return
        if kind in ('approval.request', 'clarify.request'):
            self.requests.add(('control', payload['prompt_id']))
        elif kind in ('approval.settled', 'clarify.settled'):
            self.requests.discard(('control', payload['prompt_id']))
        elif kind == 'request.open':
            self.requests.add(('viewer', payload['id']))
        elif kind == 'request.cancel':
            self.requests.discard(('viewer', payload['id']))
        elif kind != 'message.start':
            return
        transition(self.authority, self.sid, self.live, 'needs_human' if self.requests else 'running')
