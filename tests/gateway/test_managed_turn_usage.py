"""P-220: one admission's bill survives settlement, streaming and receipt replay."""
from types import SimpleNamespace

import pytest

from agent.turn_usage import add_session_usage
from agent.usage_pricing import CanonicalUsage
from gateway.run_turn_runner import TurnRunner
from gateway.session_controls import AuthorityConnection
from gateway.session_results import execution_result
from gateway.session_usage import publish_usage, tui_usage
from gateway.turn_context import TurnContext
from tests.gateway.test_surface_admission import _authority
from tui_gateway.contracts.registry import EVENTS


def test_tui_usage_keeps_uncached_zero_and_omits_unknown_cache_counts():
    stats = dict(input_tokens=0, prompt_tokens=100, output_tokens=0, completion_tokens=10,
                 cache_read_tokens=100, cache_write_tokens=0)
    usage = tui_usage(stats)
    assert (usage['input'], usage['output']) == (0, 0)
    assert (usage['cache_read'], usage['cache_write']) == (100, 0)
    legacy = tui_usage(dict(input_tokens=None, prompt_tokens=100, completion_tokens=10))
    assert (legacy['input'], legacy['output']) == (100, 10)
    assert 'cache_read' not in legacy and 'cache_write' not in legacy


async def _settle(tmp_path, monkeypatch, turns):
    """Exercise the runner, admission hand-off, SQLite settlement and canonical RPC together."""
    agent = SimpleNamespace(
        session_input_tokens=0, session_output_tokens=0, session_total_tokens=0,
        session_prompt_tokens=0, session_completion_tokens=0, session_cache_read_tokens=0,
        session_cache_write_tokens=0, session_reasoning_tokens=0, session_api_calls=0,
        provider='serving', model='model-a',
    )
    pending = iter(turns)

    def run(message, **kwargs):
        usage, result = next(pending)
        if usage is not None:
            agent.session_api_calls += 1
            add_session_usage(agent, usage, prompt_tokens=usage.prompt_tokens,
                              completion_tokens=usage.output_tokens, total_tokens=usage.total_tokens)
        if isinstance(result, Exception):
            raise result
        return {'final_response': 'ok', **result}

    agent.run_conversation = run

    async def answer(event):
        runner = TurnRunner(SimpleNamespace(session_authority=None, _consume_pending_native_image_paths=lambda key: []),
                            TurnContext(message=event.text, session_id='s', session_key='s', source=event.source))
        result = runner._run_conversation_with_approval(agent, [], None, None, None)
        execution_result.get()['result'] = result
        runner._publish_execution = lambda *args: True
        publish_usage(runner, agent, record=True)
        return result['final_response']

    authority = await _authority(tmp_path, monkeypatch, answer)
    frames, replies = [], []
    live = authority.sessions['s']
    live.event_stream.observers.add(lambda frame: frames.append(frame['params']))
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        for index in range(len(turns)):
            reply = await connection.dispatch({'id': 2, 'method': 'prompt.submit', 'params': {
                'session_id': 's', 'submission_id': f'sub-{index}', 'text': 'hello'}})
            admission_id = reply['result']['admission_id']
            await live.task
            receipt = await connection.dispatch({'id': 3, 'method': 'prompt.receipt', 'params': {
                'session_id': 's', 'admission_id': admission_id, 'include_result': True}})
            events = {f['type']: f['payload'] for f in frames if f.get('admission_id') == admission_id}
            complete = events['message.complete']
            assert complete['admission_id'] == admission_id
            replies.append((events['message.start']['turn_id'], complete, receipt['result']))
    finally:
        await connection.close()
    return replies


@pytest.mark.asyncio
async def test_cache_hit_then_uncached_input_keeps_the_two_turns_distinct(tmp_path, monkeypatch):
    settled = await _settle(tmp_path, monkeypatch, [
        (CanonicalUsage(cache_read_tokens=100, output_tokens=10), {}),
        (CanonicalUsage(input_tokens=20, output_tokens=5, reasoning_tokens=2),
         {'executed_route': {'provider': 'backup', 'model': 'model-b'}}),
    ])
    assert [(c['usage']['input'], c['usage']['cache_read'], c['usage']['output'], c['usage']['total'])
            for _, c, _ in settled] == [(0, 100, 10, 110), (20, 100, 15, 135)]
    assert settled[0][0] != settled[1][0]
    expected = [
        dict(input=0, output=10, total=110, cache_read=100, cache_write=0, reasoning=0, calls=1,
             provider='serving', model='model-a'),
        dict(input=20, output=5, total=25, cache_read=0, cache_write=0, reasoning=2, calls=1,
             provider='backup', model='model-b'),
    ]
    for (start_id, complete, receipt), turn in zip(settled, expected, strict=True):
        assert complete['turn_usage'] == receipt['turn_usage'] == turn
        assert start_id == complete['turn_id'] == receipt['turn_id']
        assert receipt['usage']['input_tokens'] == turn['input'] + turn['cache_read']
        EVENTS['message.complete'].payload.model_validate(complete)


@pytest.mark.asyncio
@pytest.mark.parametrize(('flag', 'status'), [('failed', 'error'), ('interrupted', 'interrupted')])
async def test_terminal_outcomes_distinguish_a_billed_call_from_no_execution(tmp_path, monkeypatch, flag, status):
    result = {flag: True, 'completed': False}
    billed, unexecuted = await _settle(tmp_path, monkeypatch, [
        (CanonicalUsage(input_tokens=12, cache_write_tokens=8, output_tokens=0), result), (None, result),
    ])
    _, complete, receipt = billed
    assert complete['status'] == status
    assert complete['turn_usage'] == receipt['turn_usage'] == dict(
        input=12, output=0, total=20, cache_read=0, cache_write=8, reasoning=0, calls=1,
        provider='serving', model='model-a')
    assert 'turn_usage' not in unexecuted[1] and 'turn_usage' not in unexecuted[2]


@pytest.mark.asyncio
async def test_exception_after_call_keeps_the_bill_on_the_failure_receipt(tmp_path, monkeypatch):
    [(turn_id, complete, receipt)] = await _settle(tmp_path, monkeypatch, [
        (CanonicalUsage(input_tokens=14, output_tokens=7), RuntimeError('post-call failure')),
    ])
    assert complete['status'] == 'error'
    assert complete['turn_usage'] == receipt['turn_usage']
    assert complete['turn_usage']['total'] == 21
    assert complete['turn_id'] == turn_id


def test_worker_failed_without_finalizer_uses_only_its_private_turn_counters():
    from agent.managed_worker import result_frame
    from gateway.session_managed_worker import _accepted_turn
    from gateway.session_settlement_recovery import completion_payload

    turn = dict(input=2, output=0, total=12, cache_read=7, cache_write=3, reasoning=0, calls=1)
    route = dict(provider='served', model='fallback')
    wire = result_frame(dict(failed=True, final_response='', model='selected', executed_route=route,
                             _turn_input_tokens=12, _turn_output_tokens=0, turn_usage=turn))
    captured = _accepted_turn(wire)
    assert captured['usage'] == dict(input_tokens=12, output_tokens=0, total_tokens=12)
    complete = completion_payload({'admission_id': 'a'}, {'outcome': 'failed'}, '', captured)
    assert complete['turn_usage'] == {**turn, **route}
    for invalid in ({'calls': True}, {'calls': 1, 'input': -1}, {'calls': 1, 'admission_id': 'foreign'}):
        with pytest.raises(ValueError, match='invalid_worker_result'):
            _accepted_turn({**wire, 'turn_usage': invalid})


def test_worker_voice_usage_survives_restoring_the_claimed_chat_route():
    from agent.managed_worker import result_frame
    from gateway.session_managed_worker import _accepted_turn
    from gateway.session_usage import turn_usage_fields

    voice = {"model": "spoken", "provider": "voice-service"}
    main = {"model": "chat", "provider": "main-service"}
    wire = result_frame(dict(final_response="ok", executed_route=main, voice_usage_route=voice,
                             turn_usage={"calls": 1, "total": 14}))
    captured = _accepted_turn(wire)
    assert captured["result"]["executed_route"] == main
    assert "voice_usage_route" not in captured["result"]
    assert turn_usage_fields(captured)["turn_usage"] == {"calls": 1, "total": 14, **voice}
    for malformed in ({"model": 5}, {"provider": " "}, {"turn_id": "foreign"}):
        with pytest.raises(ValueError, match="invalid_worker_result"):
            _accepted_turn({**wire, "voice_usage_route": malformed})


@pytest.mark.parametrize(('reports', 'total'), [([None], None), ([0], 0), ([5], 5), ([120, 80], 200)])
def test_provider_usage_is_independent_of_cache_warming_and_missing_data(tmp_path, monkeypatch, reports, total):
    """Cache keep-alives affect the status bar. Only the main reply prices this admission."""
    from agent.turn_usage import record_response_usage
    from tests.agent.test_turn_usage_log_line import _agent

    agent = _agent(tmp_path, monkeypatch)
    agent.provider = 'custom'

    def run(message, **kwargs):
        # A concurrent keep-alive contributes only to the cumulative counters.
        add_session_usage(agent, CanonicalUsage(cache_read_tokens=99), prompt_tokens=99,
                          completion_tokens=0, total_tokens=99)
        for call, reported in enumerate(reports, 1):
            usage = None if reported is None else SimpleNamespace(prompt_tokens=reported, completion_tokens=0)
            record_response_usage(agent, SimpleNamespace(usage=usage), messages=[{'role': 'user', 'content': message}],
                                  api_call_count=call, api_duration=0.1, compression_attempts=0, max_compression_attempts=3)
        return {'final_response': 'ok'}

    monkeypatch.setattr(agent, 'run_conversation', run)
    source = SimpleNamespace(user_id='u', user_name='User')
    runner = TurnRunner(SimpleNamespace(session_authority=None, _consume_pending_native_image_paths=lambda key: []),
                        TurnContext(message='hello', session_id='s', session_key='s', source=source))
    captured = {}
    token = execution_result.set(captured)
    try:
        runner._run_conversation_with_approval(agent, [], None, None, None)
        assert agent.session_cache_read_tokens == 99
        turn = captured['turn_usage']
        assert turn['calls'] == len(reports)
        if total is None:
            assert not {'input', 'output', 'total', 'cache_read', 'cache_write', 'reasoning'} & turn.keys()
        else:
            assert (turn['input'], turn['output'], turn['total'], turn['cache_read']) == (total, 0, total, 0)
    finally:
        execution_result.reset(token)
        agent.close()
