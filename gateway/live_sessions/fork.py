"""Create an independent desktop conversation without mutating the live messaging lane."""
from functools import partial

from gateway.live_sessions.projection import surface_mode
from gateway.session_authorities import served_profile_name
from gateway.session_local import commit_local_session, stage_local_session
from gateway.session_local_recovery import restore_local_session
from gateway.session_persistence import authority_persistence
from gateway.session_route_recovery import messaging_owner_ref
from gateway.session_runtime_workers import tracked_write
from persistence.authority.bindings import ForkSource
from persistence.core.errors import AuthorityRefusal


async def fork_local(connection, ref, params):
    authority, actor = connection.authority, connection.actor
    if not {'session:read', 'session:create', 'session:control'} <= actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    request_id = params['request_id']
    if (not isinstance(request_id, str) or not 1 <= len(request_id) <= 240
            or not isinstance(ref.session_id, str) or not ref.session_id or 'profile' in params):
        raise AuthorityRefusal('invalid_params')
    ref = messaging_owner_ref(authority, ref)
    authority.authorize(actor, ref, 'session:read')
    authority.authorize(actor, ref, 'session:control')
    live = authority.sessions[ref.session_id]
    if surface_mode(live) not in ('live_im', 'detached'):
        raise AuthorityRefusal('invalid_params', field='session_id', detail='requires a messaging conversation')
    store = authority_persistence(authority)
    staged = stage_local_session(authority, actor, {'source': 'gui', 'request_id': 'fork-local:' + request_id},
                                 client_local=connection.native_owner,
                                 desktop_local=getattr(connection.transport, 'desktop_local', False))
    if isinstance(staged, dict):
        # Serialize only against claiming the next input. An executing agent does not hold
        # this gate. The transaction checks its pre-turn watermark against the durable claim.
        async with live.claim_gate:
            with live.event_stream.lock:
                turn = live.event_stream.activity
                parent = ForkSource(ref.session_id, turn.admission_id if turn else None,
                                    turn.transcript_mark if turn else None)
            await tracked_write(authority, partial(commit_local_session, store, epoch=authority.epoch,
                                                    receipt=staged, fork_source=parent))
        child = restore_local_session(authority, staged['session_id'])
    else:
        child = staged
    row = store.sessions.get(child.session_id)
    # Replaying a request id never re-copies later turns, or aliases a different parent.
    if row is None or row.branched_from != ref.session_id or '_fork_message_count' not in row.model_config:
        raise AuthorityRefusal('admission_conflict')
    return {'session_id': child.session_id, 'parent_session_id': ref.session_id, 'source': 'gui',
            'profile': served_profile_name(authority.profile_id), 'session_surface_mode': 'local',
            'copied_messages': row.model_config['_fork_message_count']}
