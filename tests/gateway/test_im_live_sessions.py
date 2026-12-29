"""Canonical sidebar notifications, IM mirroring and an independent GUI conversation."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from gateway.config import Platform
from gateway.run_turn_runner import _NoStreamConsumer
from gateway.session import SessionSource
from gateway.session_authority import LiveSession, admission_row
from gateway.session_contract import SessionRef
from gateway.session_controls import AuthorityConnection
from persistence_assembly import close_stores_under
from tests.fixtures.storage_read import conversation, session_row
from tests.fixtures.storage_seed import seed_messages, seed_session, settle_claim
from tests.gateway.test_local_source_labels import _authority
from tests.gateway.test_local_viewer_events_turn import _delta_cb, _turn
from tests.waiting import async_wait_until
from tui_gateway.contracts.registry import check_payload


class Desktop:
    client_identity = {'kind': 'desktop', 'name': 'desktop'}

    def __init__(self):
        self.frames = []

    def write(self, frame):
        self.frames.append(frame['params'])
        return True

    def activity(self):
        return [p for p in self.frames if p.get('type') == 'sessions.activity']


async def rpc(connection, method, **params):
    return await connection.dispatch({'id': 1, 'method': method, 'params': params})


async def ok(connection, method, **params):
    result = await rpc(connection, method, **params)
    assert 'result' in result, result
    return result['result']


@pytest_asyncio.fixture
async def im(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(home))
    authority, store = await _authority(home, monkeypatch)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='channel', user_id='phone')
    parent = authority.register(source)
    desktop = Desktop()
    conn = AuthorityConnection(authority, desktop, {'user_id': 'owner', 'profile_scope': 'host'})
    try:
        yield SimpleNamespace(authority=authority, store=store, db=authority.persistence, conn=conn,
                              desktop=desktop, sid=parent.session_id, ref=parent,
                              live=authority.sessions[parent.session_id])
    finally:
        await conn.close()
        close_stores_under(home)


def claim(im, text='question'):
    im.db.admissions.admit(epoch=im.authority.epoch, principal_id='messaging:phone', session_id=im.sid,
                           request_id='input', payload={'text': text, 'native_text_v1': {
                               'event': {'text': text}, 'provenance': {'private': 'secret'}}})
    claimed = im.db.admissions.claim(epoch=im.authority.epoch, session_id=im.sid)
    im.authority._stamp_claim(im.ref, im.live, admission_row(claimed))
    return claimed


def turn_for(im, claimed):
    turn = _turn(Platform.TELEGRAM, [])
    del turn._publish_execution
    turn._approval_owner = (im.authority, im.sid, claimed.generation)
    return turn


@pytest.mark.asyncio
@pytest.mark.parametrize('identity, params, reason', [
    ({}, {'profiles': 'all'}, 'permission_denied'),
    ({'profile_scope': 'host', 'capabilities': ['session:create']}, {'profiles': 'all'}, 'permission_denied'),
    ({'profile_scope': 'host'}, {'profiles': ['default']}, 'invalid_params'),
    ({'profile_scope': 'host'}, {'profile': 'default', 'profiles': 'all'}, 'invalid_params'),
    ({'profile_scope': 'host'}, {'profile': 'foreign'}, 'profile_mismatch'),
])
async def test_watch_requires_a_readable_host_grant_and_one_selector(im, identity, params, reason):
    client = AuthorityConnection(im.authority, Desktop(), {'user_id': 'owner', **identity})
    try:
        reply = await rpc(client, 'sessions.watch', **params)
        assert reply['error']['message'] == reason
        claim(im)
        await asyncio.sleep(0)
        assert not client.transport.frames
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_watch_tracks_prompt_settlement_and_route_detach_without_subscribing_to_text(im):
    result = await ok(im.conn, 'sessions.watch', profiles='all')
    assert result['seq'] == 0 and not im.live.event_stream.has_subscribers()
    row = claim(im)
    gate = SimpleNamespace(clarify_id='p', question='private question', event=asyncio.Event(),
                           choices=[], multi_select=False)
    im.live.controls.register_clarify(im.sid, row.generation, gate)
    assert (await ok(im.conn, 'session.active_list'))['sessions'][0]['status'] == 'waiting'
    gate.event.set()
    im.live.controls.snapshot(im.sid, row.generation)
    settle_claim(im.db, row)
    im.live.event_stream.publish(im.sid, {'text': 'private answer'})
    im.authority._publish_pending(im.ref)
    im.authority.name_lane(im.live.route, 'replacement', im.live.source)
    await asyncio.sleep(0)
    frames = im.desktop.activity()
    assert [f['payload']['items'][0]['state'] for f in frames] == ['running', 'needs_human', 'running', 'idle', 'detached']
    assert len(frames) == len(im.desktop.frames)
    for seq, frame in enumerate(frames, 1):
        check_payload('sessions.activity', frame['payload'])
        assert 'session_id' not in frame
        assert frame['payload'] == {'seq': seq, 'profile': 'default', 'items': [
            {'target_session_id': im.sid, 'state': frame['payload']['items'][0]['state']}]}
    # Closed, unviewed detached history is absent until the pane attaches again.
    assert not (await ok(im.conn, 'session.active_list'))['sessions']
    await ok(im.conn, 'session.resume', session_id=im.sid)
    assert (await ok(im.conn, 'session.active_list'))['sessions'][0]['session_surface_mode'] == 'detached'
    await ok(im.conn, 'sessions.unwatch')
    im.authority.name_lane('agent:main:telegram:dm:new', im.sid, SessionSource(Platform.TELEGRAM, 'new'))
    await asyncio.sleep(0)
    assert im.desktop.activity() == frames


@pytest.mark.asyncio
@pytest.mark.parametrize('final_state', ['idle', 'detached'])
async def test_watch_preserves_active_turn_across_lane_changes(im, final_state):
    from gateway.session_detached import detach
    from gateway.session_runtime_workers import mutation_tasks
    from gateway.session_settlement_recovery import settle_and_deliver

    await ok(im.conn, 'sessions.watch')
    route, source = im.live.route, im.live.source
    row = claim(im)
    detach(im.authority, im.live, im.sid)
    im.authority.name_lane(route, im.sid, source)
    controls = im.live.controls
    controls.remote_responders['approval'] = lambda *args: None
    controls.register(im.sid, route, row.generation, {'request_id': 'approval', 'command': 'private'})
    im.authority.name_lane(route, 'replacement', source)
    if final_state == 'idle':
        im.authority.name_lane(route, im.sid, source)
    assert im.live.detached == (final_state == 'detached')
    await asyncio.sleep(0)
    assert [f['payload']['items'][0]['state'] for f in im.desktop.activity()] == ['running', 'needs_human']

    controls.respond(im.sid, row.generation, 'approval', {'choice': 'deny'})
    im.authority.executing.pop(im.sid)
    assert await settle_and_deliver(im.authority, im.live, im.ref, admission_row(row), 'done', 'completed')
    await asyncio.gather(*mutation_tasks(im.authority))
    await asyncio.sleep(0)
    assert im.live.event_stream.activity is None
    assert [f['payload']['items'][0]['state'] for f in im.desktop.activity()] == [
        'running', 'needs_human', 'running', final_state]


@pytest.mark.asyncio
@pytest.mark.parametrize('recovery', ['unknown', 'refused', 'discarded'])
async def test_watch_clears_activity_when_settlement_skips_completion(im, monkeypatch, recovery):
    from gateway import session_settlement_recovery as settlement
    from gateway.session_runtime_workers import mutation_tasks
    from persistence.core.errors import AuthorityRefusal

    if recovery == 'discarded':
        im.authority.name_lane(im.live.route, 'replacement', im.live.source)
    await ok(im.conn, 'sessions.watch')
    frames = []
    im.live.event_stream.observers.add(frames.append)
    row = claim(im)
    im.authority.executing.pop(im.sid)
    mark_unknown = settlement._mark_unknown

    async def fail_settlement(*args):
        raise OSError('settlement unavailable')

    def recover(owner, claim_row):
        if recovery == 'refused':
            raise AuthorityRefusal('stale_epoch')
        status = mark_unknown(owner, claim_row)
        if recovery == 'discarded':
            # The operator resolves uncertainty while the drain awaits its recovery write.
            im.db.admissions.resolve_unknown(epoch=owner.epoch, admission_id=row.admission_id,
                                             generation=row.generation)
        return status

    monkeypatch.setattr(settlement, 'settle_with_retry', fail_settlement)
    monkeypatch.setattr(settlement, '_mark_unknown', recover)
    advance = await settlement.settle_and_deliver(im.authority, im.live, im.ref, admission_row(row), 'lost', 'completed')
    await asyncio.gather(*mutation_tasks(im.authority))
    await asyncio.sleep(0)
    assert advance is (recovery == 'discarded')
    assert not any(f['params']['type'] == 'message.complete' for f in frames)
    assert im.live.event_stream.activity is None
    assert [f['payload']['items'][0]['state'] for f in im.desktop.activity()] == [
        'running', 'detached' if recovery == 'discarded' else 'idle']


@pytest.mark.asyncio
async def test_watch_rechecks_each_sibling_row_and_closes_with_the_socket(im):
    from gateway.session_authorities import SessionAuthorities
    from gateway.session_authority import SessionAuthority
    from persistence_assembly import open_persistence, profile_scope

    root = Path(im.authority.profile_id)
    other = root / 'profiles' / 'second'
    other.mkdir(parents=True)
    registry = im.authority.runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    registry.add(root, im.authority)
    with open_persistence(profile_scope(home=other)) as db:
        second = SessionAuthority(im.authority.runner, profile_id=str(other), instance_id='two', persistence=db,
                                  epoch=db.runtime.begin_epoch(instance_id='two'))
        registry.add(other, second, name='second')
        await ok(im.conn, 'sessions.watch', profile='second')
        claim(im)
        for sid, user in [('denied', 'other'), (im.sid, im.conn.actor.subject)]:
            seed_session(db, sid, 'gui')
            live = second.sessions[sid] = LiveSession(SessionSource(Platform.LOCAL, sid, user_id=user), sid)
            ref = SessionRef(second.profile_id, sid)
            claim(SimpleNamespace(db=db, sid=sid, authority=second, live=live, ref=ref))
        await asyncio.sleep(0)
        assert [p['payload'] for p in im.desktop.activity()] == [
            {'profile': 'second', 'seq': 1, 'items': [{'target_session_id': im.sid, 'state': 'running'}]}]
        await im.conn.close()
        live.event_stream.publish(im.sid, {})
        await asyncio.sleep(0)
        assert len(im.desktop.frames) == 1


@pytest.mark.asyncio
async def test_late_resume_sees_bounded_prefix_tools_and_retry_cursor_without_im_delivery(im):
    row = claim(im, '问' * 5000)
    turn = turn_for(im, row)
    delta = _delta_cb(turn)
    with pytest.raises(_NoStreamConsumer):
        delta('🌙' * 20000)
    assert not im.live.event_stream.has_subscribers()
    turn.combined_tool_start_callback('call', 'read_file', {'path': 'private'})
    snapshot = await ok(im.conn, 'session.resume', session_id=im.sid, omit_messages=True)
    active = snapshot['active_turn']
    assert active['text'] == '🌙' * 4096 and active['truncated']
    assert active['offset'] == 40000 and active['attempt'] == 1
    assert active['admission_id'] == row.admission_id
    assert active['tools'] == [{'tool_id': 'call', 'name': 'read_file'}]
    assert snapshot['session_surface_mode'] == 'live_im'
    assert snapshot['pending'][0]['display_text'] == '问' * 2048
    assert snapshot['pending'][0]['text'] == '问' * 2048
    turn.combined_tool_complete_callback('call', 'read_file', {}, 'finished')
    delta.reset()
    with pytest.raises(_NoStreamConsumer):
        delta('new')
    await async_wait_until(lambda: any(f['type'] == 'message.delta' for f in im.desktop.frames))
    frame = im.desktop.frames[-1]
    assert frame['type'] == 'message.delta' and frame['seq'] > snapshot['last_sequence']
    assert frame['payload'] == {'turn_id': active['turn_id'], 'attempt': 2, 'segment': 0, 'text': 'new', 'offset': 0}
    again = (await ok(im.conn, 'session.resume', session_id=im.sid))['active_turn']
    assert (again['text'], again['tools'], again['truncated']) == ('new', [], False)


@pytest.mark.asyncio
async def test_observer_only_wires_tool_generation_and_joins_prompt_by_admission(im):
    from gateway import local_viewer_events
    await ok(im.conn, 'session.resume', session_id=im.sid)
    row = claim(im, 'hello' * 500)
    turn = turn_for(im, row)
    await async_wait_until(lambda: any(f['type'] == 'session.info' for f in im.desktop.frames))
    start = next(f for f in im.desktop.frames if f['type'] == 'message.start')
    pending = next(f['payload']['pending'][0] for f in im.desktop.frames if f['type'] == 'session.info')
    assert start['admission_id'] == pending['admission_id'] == row.admission_id
    assert start['payload']['display_text'] == pending['display_text'] == ('hello' * 500)[:2048]
    assert 'secret' not in str(im.desktop.frames)
    agent = SimpleNamespace(tool_gen_callback=None, reasoning_callback=None, _print_fn=None)
    before = vars(agent).copy()
    previous = local_viewer_events.wire_observer(turn, agent)
    assert vars(agent) == {**before, 'tool_gen_callback': agent.tool_gen_callback}
    agent.tool_gen_callback('lookup')
    local_viewer_events.restore(agent, previous)
    assert vars(agent) == before
    await async_wait_until(lambda: im.desktop.frames[-1]['type'] == 'tool.generating')
    assert not any(f['type'] == 'user.message' for f in im.desktop.frames)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['live_im', 'detached', 'read_only'])
async def test_resume_and_info_agree_on_the_surface(im, mode):
    if mode == 'detached':
        im.authority.name_lane(im.live.route, 'replacement', im.live.source)
    elif mode == 'read_only':
        im.live.source = None
        im.live.route = 'history:' + im.sid
        await im.conn.close()
        im.conn = AuthorityConnection(im.authority, im.desktop, {'user_id': 'owner'}, operator=True)
    snapshot = await ok(im.conn, 'session.resume', session_id=im.sid)
    info = await ok(im.conn, 'session.info', session_id=im.sid)
    assert snapshot['session_surface_mode'] == info['session_surface_mode'] == mode
    assert snapshot['active_turn'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('detached,running', [(False, True), (True, False), (True, True), (False, False)])
async def test_local_fork_copies_only_settled_history_without_touching_the_im_lane(im, detached, running):
    seed_messages(im.db, im.sid, {'role': 'user', 'content': 'previous'}, {'role': 'assistant', 'content': 'answer'})
    lane = im.live.route
    if detached:
        im.authority.name_lane(lane, 'replacement', im.live.source)
    if running:
        claim(im)
        seed_messages(im.db, im.sid, {'role': 'user', 'content': 'pending'}, {'role': 'assistant', 'content': 'partial'})
    before = (im.live.route, im.live.source, im.store.lookup_by_session_key(lane).session_id,
              session_row(im.db, im.sid), im.db.admissions.list(session_id=im.sid))
    args = {'session_id': im.sid, 'request_id': 'fork-once'}
    fork = await ok(im.conn, 'session.fork_local', **args)
    child = fork['session_id']
    assert fork == await ok(im.conn, 'session.fork_local', **args)
    assert fork['parent_session_id'] == im.sid and fork['copied_messages'] == 2
    assert child != im.sid and fork['source'] == 'gui' and fork['session_surface_mode'] == 'local'
    data = session_row(im.db, child)
    assert data['source'] == 'gui' and data['parent_session_id'] == im.sid
    assert [m['content'] for m in conversation(im.db, child)] == ['previous', 'answer']
    receipt = im.db.bindings.receipt(child)
    assert receipt.policy['source'] == 'gui' and receipt.route != lane
    assert receipt.entry['origin']['platform'] == 'local'
    snapshot = await ok(im.conn, 'session.resume', session_id=child)
    assert snapshot['session_surface_mode'] == 'local' and snapshot['pending'] == []
    sent = await ok(im.conn, 'prompt.submit', session_id=child, text='continue', input_id='next')
    assert sent['status'] == 'queued'
    assert (im.live.route, im.live.source, im.store.lookup_by_session_key(lane).session_id,
            session_row(im.db, im.sid), im.db.admissions.list(session_id=im.sid)) == before


@pytest.mark.asyncio
async def test_fork_rejects_foreign_profiles_and_insufficient_grants(im):
    for capabilities in (['session:read'], ['session:create'], ['session:read', 'session:create']):
        client = AuthorityConnection(im.authority, Desktop(), {'user_id': 'owner', 'capabilities': capabilities})
        try:
            args = {'session_id': im.sid, 'request_id': 'fork'}
            denied = await rpc(client, 'session.fork_local', **args)
            assert denied['error']['message'] == 'permission_denied'
            wrong = await rpc(client, 'session.fork_local', **args, profile='other')
            assert wrong['error']['message'] == 'profile_mismatch'
        finally:
            await client.close()
    assert not im.db.bindings.local_session_ids()


@pytest.mark.asyncio
async def test_native_input_sets_unread_once_and_existing_patch_clears_it(tmp_path, monkeypatch):
    from gateway.config import GatewayConfig, PlatformConfig
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from hermes_cli.web_models import SessionRename
    from hermes_cli.web_routers.sessions import get_session_detail, rename_session_endpoint
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('WHATSAPP_ALLOWED_USERS', '15551234567')
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    adapter = WhatsAppAdapter(PlatformConfig(enabled=True, extra={'session_path': str(tmp_path / 'wa')}))
    adapter.gateway_runner, runner.adapters = runner, {Platform.WHATSAPP: adapter}
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path.resolve()), instance_id='owner')
    authority._schedule = lambda ref: None
    runner._wire_adapter_handlers(adapter)
    chat = '15551234567@s.whatsapp.net'
    source = adapter.build_source(chat_id=chat, user_id=chat, chat_type='dm')
    conn = AuthorityConnection(authority, Desktop(), {'user_id': 'owner', 'profile_scope': 'host'})

    async def send(mid):
        return await authority.admit_native(MessageEvent(text='hello', source=source, message_id=mid))

    try:
        first = await send('m1')
        sid = first.ref.session_id
        row = authority.persistence.sessions.get(sid)
        assert row.last_read_at == 0.0 and (await get_session_detail(sid))['unread']
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_authority=authority)),
                                  state=SimpleNamespace(native_http_principal={
                                      'subject': conn.actor.subject, 'instance_id': authority.instance_id,
                                      'profile_id': authority.profile_id}))
        payload = SessionRename(unread=False, request_id='read', expected_revision=row.runtime_revision,
                                expected_generation=row.runtime_generation)
        assert (await rename_session_endpoint(sid, payload, request))['ok']
        await send('m1')
        assert not (await get_session_detail(sid))['unread']
        await ok(conn, 'session.resume', session_id=sid)
        await send('m2')
        assert authority.persistence.sessions.get(sid).last_read_at > 0
        await conn.close()
        await send('m3')
        assert authority.persistence.sessions.get(sid).last_read_at == 0
    finally:
        await conn.close()
        close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_non_streaming_turn_wires_only_progress_and_never_accepts_a_partial_reply(im):
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext
    from tests.gateway.test_local_viewer_events_submit import _RecordingAgent, _gateway_runner

    await ok(im.conn, 'session.resume', session_id=im.sid)
    row = claim(im)
    generated = []

    class Agent(_RecordingAgent):
        def run_conversation(self, message, **kwargs):
            assert self.reasoning_callback is None and getattr(self, '_print_fn', None) is None
            assert callable(self.tool_gen_callback)
            self.tool_gen_callback('read_file')
            with pytest.raises(_NoStreamConsumer):
                self.stream_delta_callback('partial')
            self.stream_delta_callback.reset()
            with pytest.raises(_NoStreamConsumer):
                self.stream_delta_callback('whole')
            generated.append(self)
            return {'final_response': 'whole', 'messages': []}

    ctx = TurnContext(source=im.live.source, message='question', history=[], session_id=im.sid,
                      session_key=im.live.route, user_config={}, AIAgent=Agent,
                      resolve_display_setting=lambda *_a, **_k: False, _run_still_current=lambda: True,
                      _hooks_ref=SimpleNamespace(loaded_hooks=False))
    runner = _gateway_runner()
    runner._delivery_adapter_for.return_value = None
    turn = TurnRunner(runner, ctx)
    turn._approval_owner = (im.authority, im.sid, row.generation)
    turn._schedule = lambda coro, _msg: coro.close()
    result = turn.run_sync()
    assert result['final_response'] == 'whole'
    assert generated[0].tool_gen_callback is None
    await async_wait_until(lambda: sum(f['type'] == 'message.delta' for f in im.desktop.frames) == 2)
    assert [(p['payload']['attempt'], p['payload']['text']) for p in im.desktop.frames
            if p['type'] == 'message.delta'] == [(1, 'partial'), (2, 'whole')]
    assert [p['payload']['name'] for p in im.desktop.frames if p['type'] == 'tool.generating'] == ['read_file']


@pytest.mark.asyncio
async def test_fork_guards_foreign_parent_metadata_and_rolls_back_the_whole_child(im):
    from tests.fixtures.storage_holder import raw_holder
    raw_holder(im.db)._execute_write(lambda c: c.execute(
        "UPDATE sessions SET profile_name='foreign' WHERE id=?", (im.sid,)))
    rejected = await rpc(im.conn, 'session.fork_local', session_id=im.sid, request_id='reject')
    assert rejected['error']['message'] == 'profile_mismatch'
    assert im.db.bindings.local_session_ids() == []
    assert im.store.lookup_by_session_key(im.live.route).session_id == im.sid


@pytest.mark.asyncio
async def test_watch_handles_a_prompt_from_a_second_session_on_the_same_socket(im):
    await ok(im.conn, 'sessions.watch', profiles='all')
    second = im.authority.register(SessionSource(Platform.TELEGRAM, 'other', user_id='phone'))
    live = im.authority.sessions[second.session_id]
    claim(SimpleNamespace(authority=im.authority, db=im.db, sid=second.session_id, ref=second, live=live))
    claims = live.controls
    for key in ('first', 'second'):
        claims.remote_responders[key] = lambda *args: None
        claims.register(second.session_id, live.route, 1, {'request_id': key, 'command': 'private'})
    for key in ('first', 'second'):
        claims.respond(second.session_id, 1, key, {'choice': 'deny'})
    await asyncio.sleep(0)
    assert [p['payload']['items'][0] for p in im.desktop.activity()] == [
        {'target_session_id': second.session_id, 'state': state} for state in ('running', 'needs_human', 'running')]
    assert not im.live.event_stream.has_subscribers()


@pytest_asyncio.fixture
async def multiplex(tmp_path, monkeypatch):
    from gateway.run_runtime import initialize_gateway_runtime
    from gateway.runtime_ownership import process_ownership
    from tests.gateway.test_session_authorities_multiplex import _reserve_homes, _runner

    root, homes = _reserve_homes(tmp_path, monkeypatch, names=('research',))
    process_ownership.reserve([home for _, home in homes])
    runner = _runner(root, homes)
    try:
        await initialize_gateway_runtime(runner)
        authorities = runner.session_authorities
        launch, research = authorities.launch, authorities.for_home(homes[1][1])
        yield runner, launch, research
    finally:
        for owner in runner.session_authorities:
            close_stores_under(owner.persistence.scope.profile_dir)
        for _, home in homes:
            process_ownership.release(home)


@pytest.mark.asyncio
async def test_multiplex_fork_and_watch_use_the_named_home_even_when_the_id_collides(multiplex):
    _, launch, research = multiplex
    conn = AuthorityConnection(launch, Desktop(), {'user_id': 'desktop', 'profile_scope': 'host'})
    try:
        await ok(conn, 'sessions.watch', profiles='all')
        for owner, word in ((launch, 'home'), (research, 'paper')):
            db = owner.persistence
            seed_session(db, 'shared', 'telegram')
            seed_messages(db, 'shared', {'role': 'user', 'content': word},
                          {'role': 'assistant', 'content': 'ok'})
            live = owner.sessions['shared'] = LiveSession(SessionSource(Platform.TELEGRAM, word), word)
            claim(SimpleNamespace(db=db, sid='shared', authority=owner, live=live,
                                  ref=SessionRef(owner.profile_id, 'shared')))
        await asyncio.sleep(0)
        assert [f['payload']['profile'] for f in conn.transport.activity()] == ['default', 'research']
        args = {'session_id': 'shared', 'profile': 'research', 'request_id': 'new'}
        fork = await ok(conn, 'session.fork_local', **args)
        assert fork['profile'] == 'research'
        child = fork['session_id']
        assert [r['content'] for r in conversation(research.persistence, child)] == ['paper', 'ok']
        assert research.persistence.bindings.receipt(child).route.startswith('agent:research:local:')
        assert launch.persistence.sessions.get(child) is None
        research.retiring = True
        live.event_stream.publish('shared', {})
        await asyncio.sleep(0)
        assert len(conn.transport.activity()) == 2
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_resume_snapshot_bounds_tool_fields_and_ignores_late_callbacks(im):
    row = claim(im)
    for number in range(25):
        im.authority.publish_execution(im.sid, row.generation, 'tool.start',
                                       {'name': 'x' * 5000, 'tool_id': str(number) + 'y' * 1000, 'args': {'key': 'secret'}})
    snapshot = await ok(im.conn, 'session.resume', session_id=im.sid)
    tools = snapshot['active_turn']['tools']
    assert len(tools) == 16
    assert all(len(t['name']) == len(t['tool_id']) == 128 for t in tools)
    assert 'secret' not in str(tools)
    im.authority.executing.pop(im.sid)
    assert not im.authority.publish_execution(im.sid, row.generation, 'message.delta', {'text': 'stale'})
    settle_claim(im.db, row)
    assert (await ok(im.conn, 'session.resume', session_id=im.sid))['active_turn'] is None


@pytest.mark.asyncio
async def test_fork_is_idempotent_and_does_not_replay_a_different_parent(im):
    args = {'session_id': im.sid, 'request_id': 'retry'}
    first = await ok(im.conn, 'session.fork_local', **args)
    assert first['copied_messages'] == 0
    seed_messages(im.db, im.sid, {'role': 'user', 'content': 'later'}, {'role': 'assistant', 'content': 'reply'})
    assert await ok(im.conn, 'session.fork_local', **args) == first
    assert not conversation(im.db, first['session_id'])
    another = im.authority.register(SessionSource(Platform.TELEGRAM, 'other'))
    conflict = await rpc(im.conn, 'session.fork_local', session_id=another.session_id, request_id='retry')
    assert conflict['error']['message'] == 'admission_conflict'
    assert im.db.bindings.local_session_ids() == [first['session_id']]


@pytest.mark.asyncio
async def test_fork_keeps_the_committed_segment_if_the_agent_rotates_while_running(im):
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage

    def compress(parent, child, text):
        im.db.lineage.publish_compression_child(
            parent, CompressionChild(session_id=child, source='telegram'),
            [NewMessage.from_live({'role': 'user', 'content': text})],
            require_compression_lease=False,
        )

    seed_messages(im.db, im.sid, {'role': 'user', 'content': 'archived'})
    compress(im.sid, 'committed', 'prior history')
    claim(im)
    seed_messages(im.db, 'committed', {'role': 'assistant', 'content': 'partial'})
    compress('committed', 'in-flight', 'uncommitted handoff')
    result = await ok(im.conn, 'session.fork_local', session_id=im.sid, request_id='rotation')
    assert [row['content'] for row in conversation(im.db, result['session_id'])] == ['prior history']
    assert im.db.lineage.tip(im.sid) == 'in-flight'


@pytest.mark.asyncio
async def test_fork_refuses_unproven_running_history_without_leaving_a_receipt(im):
    im.db.admissions.admit(epoch=im.authority.epoch, principal_id='messaging:phone', session_id=im.sid,
                           request_id='lost', payload={'text': 'not settled'})
    im.db.admissions.claim(epoch=im.authority.epoch, session_id=im.sid)
    seed_messages(im.db, im.sid, {'role': 'user', 'content': 'partial input'})
    result = await rpc(im.conn, 'session.fork_local', session_id=im.sid, request_id='lost')
    assert result['error']['message'] == 'unknown_execution'
    assert not im.db.bindings.local_session_ids()


@pytest.mark.asyncio
async def test_host_ticket_observes_and_forks_a_running_sibling_over_the_canonical_socket(multiplex):
    import json
    from websockets.asyncio.client import connect
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from tests.gateway.test_unified_gateway_native_live import ok as ws_ok, rpc as ws_rpc

    runner, launch, research = multiplex
    runner.session_runtime_descriptor['state'] = 'ready'
    api = await start_gateway_api(runner)

    def socket(scope):
        ticket = runner.session_ticket_store.mint(profile_id=launch.profile_id, subject='uid:1',
                                                 purpose='interactive', scope=scope)
        return connect(api.api_origin.replace('http:', 'ws:') + '/api/ws',
                       subprotocols=['hermes-gateway-v1', 'hermes-gateway-ticket.' + ticket], open_timeout=30)

    try:
        async with socket('profile') as client:
            response = await ws_rpc(client, 'sessions.watch', profiles='all')
            assert response['error']['message'] == 'permission_denied'
        async with socket('host') as client:
            assert await ws_ok(client, 'sessions.watch', profiles='all') == {'watching': True, 'seq': 0}
            sid = 'secondary-im'
            db = research.persistence
            seed_session(db, sid, 'telegram')
            seed_messages(db, sid, {'role': 'user', 'content': 'committed'})
            live = research.sessions[sid] = LiveSession(SessionSource(Platform.TELEGRAM, 'phone'), 'lane')
            claim(SimpleNamespace(db=db, sid=sid, authority=research, live=live, ref=SessionRef(research.profile_id, sid)))
            async with asyncio.timeout(20):
                while True:
                    frame = json.loads(await client.recv())
                    params = frame.get('params', {})
                    assert 'session_id' not in params
                    if params.get('type') == 'sessions.activity':
                        break
            assert params['payload'] == {'profile': 'research', 'seq': 1, 'items': [
                {'target_session_id': sid, 'state': 'running'}]}
            seed_messages(db, sid, {'role': 'assistant', 'content': 'partial'})
            branch = await ws_ok(client, 'session.fork_local', profile='research', session_id=sid, request_id='fork')
            resumed = await ws_ok(client, 'session.resume', profile='research', session_id=branch['session_id'])
            assert resumed['session_surface_mode'] == 'local'
            assert [message['content'] for message in resumed['messages']] == ['committed']
            assert await ws_ok(client, 'sessions.unwatch') == {'watching': False}
    finally:
        await stop_gateway_api(api)
