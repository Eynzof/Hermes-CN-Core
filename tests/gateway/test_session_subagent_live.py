"""A viewer of the parent session follows a delegated child live over the shared gateway, with no file reads.

The owner already publishes ``subagent.*`` to the parent session's viewers. What those frames lack
(a tool's result and outcome, and any tool of a nested child) is in the child's stored rows, because
the tool-call turn is persisted before the tool runs. ``session.transcript`` with ``subagent_id`` serves
those rows as display rows (adapted from #140477's ``subagent.transcript`` live test).
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env


@pytest.fixture(scope='module')
def receipt(tmp_path_factory):
    return _run_probe(tmp_path_factory.mktemp('subagent-live'))


def _run_probe(tmp_path, *args):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir()
    user.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               PYTHONPATH=str(root), PYTHONUNBUFFERED='1')
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/subagent_live_peer.py'), *args],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=150, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads((home / 'receipt.json').read_text(encoding='utf-8'))


def _shown(reply):
    return [(m['role'], m.get('name') or m.get('text')) for m in reply['rows'] if m['row_kind'] == 'message']


def test_a_running_child_shows_its_rows_so_far(receipt):
    for name, goal in (('leaf_running', 'LEAF_GOAL'), ('child_running', 'CHILD_GOAL')):
        reply = receipt[name]
        assert reply['available'] and reply['running'], (name, reply)
        # The pending tool-call turn has no text, so the display rows hold only the goal (plus any
        # verbatim user-request brief prefix from P-178) until it ends.
        first_role, first_text = _shown(reply)[0]
        assert first_role == 'user' and first_text.endswith(goal) and first_text.count('## User request (verbatim)') <= 1, reply
        assert not any(m['role'] == 'tool' for m in reply['rows']), reply


def test_the_cursor_then_brings_the_result_and_the_answer(receipt):
    after = receipt['leaf_after']
    assert not after['running'] and _shown(after) == [('tool', 'terminal'), ('assistant', 'LEAF_FINAL')], after
    # A running child only appends: the poll stays on the cursor.
    assert not after['reset'] and receipt['leaf_running']['reset'], after
    assert receipt['leaf_done']['rows'][-2:] == after['rows']
    assert ('tool', 'delegate_task') in _shown(receipt['child_done']), receipt['child_done']
    assert _shown(receipt['child_done'])[-1] == ('assistant', 'CHILD_FINAL'), receipt['child_done']


def test_continued_leaf_appends_to_its_transcript_and_wakes_the_live_desktop_parent(receipt):
    original, continued = receipt['leaf_done'], receipt['continued']
    result = continued['result']
    assert result['subagent_id'] == original['subagent_id'] and result['delegation_id'] and result['error'] is None
    assert continued['parent'] == receipt['session_id'] and continued['outcome'] == 'completed'
    assert continued['transcript']['child_session_id'] == original['child_session_id']
    assert _shown(continued['transcript']) == _shown(original) + [('user', 'LEAF_FOLLOWUP'), ('assistant', 'FOLLOWUP_DONE')]


def test_parent_viewers_get_subagent_frames_and_another_session_gets_none(receipt):
    child, leaf = receipt['list']
    seen = {(f['subagent_id'], f['type']) for f in receipt['frames']}
    for row in (child, leaf):
        assert {(row['subagent_id'], t) for t in ('subagent.spawn_requested', 'subagent.start',
                                                   'subagent.complete')} <= seen, receipt['frames']
    assert (child['subagent_id'], 'subagent.tool') in seen
    assert all(f['session_id'] == receipt['session_id'] for f in receipt['frames'])
    assert {f['child_session_id'] for f in receipt['frames'] if f['subagent_id'] == leaf['subagent_id']} == {
        leaf['child_session_id']}
    assert next(f for f in receipt['frames'] if f['subagent_id'] == leaf['subagent_id'])['parent_id'] == child['subagent_id']
    assert receipt['foreign_frames'] == []
    assert receipt['foreign_read']['available'] is False and receipt['foreign_read']['rows'] == []


def test_forked_leaf_replays_orchestrator_request_and_continues_on_its_own_rows(tmp_path):
    result = _run_probe(tmp_path, '--fork')
    requests = json.loads((tmp_path / 'state' / 'requests.json').read_text(encoding='utf-8'))
    turns = [r for r in requests if any(m['role'] == 'user' and 'CHILD_GOAL' in str(m.get('content'))
                                       for m in r.get('messages', []))]
    parent, leaf = turns[:2]
    prefix = parent['messages']
    assert leaf['messages'][:len(prefix)] == prefix and leaf['tools'] == parent['tools']
    assert 'forked subagent' in leaf['messages'][-1]['content'] and 'LEAF_GOAL' in leaf['messages'][-1]['content']
    assert leaf['messages'][-1]['role'] == 'user'
    calls = [call['id'] for msg in leaf['messages'] for call in msg.get('tool_calls') or ()]
    assert calls and calls == [msg['tool_call_id'] for msg in leaf['messages'] if msg['role'] == 'tool']
    follow = next(r for r in turns if r['messages'][-1].get('content') == 'LEAF_FOLLOWUP')
    assert follow['messages'][:len(leaf['messages'])] == leaf['messages']
    assert follow['messages'][-2]['content'] == 'LEAF_FINAL'
    # The stable branch includes the original user words exactly once in each child's brief.
    brief = '## User request (verbatim)\ndelegate it\n\nLEAF_GOAL'
    assert _shown(result['leaf_running']) == [('user', brief)]
    assert _shown(result['continued']['transcript']) == [
        ('user', brief), ('tool', 'terminal'), ('assistant', 'LEAF_FINAL'),
        ('user', 'LEAF_FOLLOWUP'), ('assistant', 'FOLLOWUP_DONE')]
    assert result['continued']['transcript']['child_session_id'] == result['leaf_done']['child_session_id']
    assert result['foreign_read']['available'] is False
