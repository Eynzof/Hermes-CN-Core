"""The two subagent.continue transports dispatch into the owning conversation's real completion queue."""
import asyncio
from pathlib import Path
from queue import Queue
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authorities import owner_scope
from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.tools.test_delegate_continue import _completion, _parent, _ScriptedModel, _spawn
from tests.tools.test_delegate_resumable import _db_rows, _FailingModel

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=["canonical", "legacy"])
async def client(request, tmp_path, monkeypatch):
    from tui_gateway import server

    root = tmp_path / ".hermes"
    home = root / "profiles" / "beta"
    home.mkdir(parents=True)
    (home / ".env").write_text("PROFILE_KEY=secondary\n")
    (home / "config.yaml").write_text("delegation:\n  max_concurrent_children: 1\n")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("PROFILE_KEY", "launch")
    legacy = request.param == "legacy"
    with open_persistence(profile_scope(home=home)) as db:
        parent = _parent(db=db)
        sid = "ui-owner" if legacy else parent.session_id
        route = parent.session_id if legacy else "agent:beta:telegram:dm:42"
        replies = Queue()
        transport = SimpleNamespace(write=replies.put)
        owner = dict(transport=transport, agent=parent, session_key=parent.session_id,
                     source="tui", profile_home=str(home))
        monkeypatch.setattr(server, "_sessions", {sid: owner} if legacy else {})
        store = SimpleNamespace(_lock=threading.Lock(), _entries={route: SimpleNamespace(session_id=parent.session_id)})
        runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True), session_store=store,
                                 _delivery_adapter_for=lambda source: None,
                                 _cached_agent_for=lambda key: owner.get("agent") if key == route else None)
        authority = SessionAuthority(runner, profile_id=str(home), instance_id="current", persistence=db,
                                     epoch=db.runtime.begin_epoch(instance_id="current"))
        authority.sessions[sid] = LiveSession(SessionSource(Platform.TELEGRAM, "42", profile="beta"), route)
        connection = AuthorityConnection(authority, transport, {"user_id": "owner"})

        async def call(**params):
            frame = {"id": 1, "method": "subagent.continue", "params": params}
            if not legacy:
                return await connection.dispatch(frame)
            reply = server.dispatch(frame, transport=transport)
            return reply if reply is not None else await asyncio.to_thread(replies.get, timeout=10)

        try:
            yield SimpleNamespace(call=call, sid=sid, parent=parent, owner=owner, home=home, route=route,
                                  legacy=legacy, authority=authority, connection=connection)
        finally:
            await connection.close()


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_resume_appends_and_detaches_in_the_live_owners_profile(client, failed, wrapped):
    from agent.secret_scope import get_secret
    from gateway.session_context import async_delivery_supported, get_session_env
    from hermes_constants import get_hermes_home
    from approval.context import get_current_session_key
    from agent.subagents.registry import _recent_subagents

    model = _FailingModel() if failed else _ScriptedModel()
    with owner_scope(client.authority), patch("run_agent.AIAgent", side_effect=model):
        sub, first = _spawn(client.parent, "initial")
    if failed:  # Only the secondary profile's durable record remains.
        _recent_subagents.pop(sub, None)
    if wrapped:
        # A gateway wrapper may expose no db_path. Its paired persistence handle still owns the store.
        client.parent._session_db = SimpleNamespace()
    seen = []

    def build(**kwargs):
        seen.append((threading.get_ident(), get_hermes_home(), get_secret("PROFILE_KEY"),
                     get_current_session_key(), get_session_env("HERMES_UI_SESSION_ID"),
                     get_session_env("HERMES_SESSION_SOURCE"), async_delivery_supported()))
        return model(**kwargs)

    with patch("run_agent.AIAgent", side_effect=build):
        reply = await client.call(session_id=client.sid, subagent_id=sub, text=" next ", profile="beta")
        result = reply["result"]
        did = result["delegation_id"]
        assert did and did != first, reply
        assert result == dict(status="continued", subagent_id=sub, delegation_id=did, error=None)
        event = await asyncio.to_thread(_completion, did)
    [(worker, *scope)] = seen
    assert worker != threading.get_ident()
    assert scope == [client.home, "secondary", client.route, client.sid, "tui" if client.legacy else "telegram", True]
    assert event["parent_session_id"] == client.parent.session_id
    assert event["session_key"] == client.route and event["origin_ui_session_id"] == client.sid
    if client.legacy:
        from tui_gateway import server
        assert server._session_owns_notification_event(client.sid, client.owner, event)
    assert event["results"][0]["summary"] == "done: next"
    initial, followup = model.turns
    assert initial["session_id"] == followup["session_id"]
    assert followup["history"][-1]["content"].endswith("initial")
    stored = conversation(client.parent.persistence, initial["session_id"])
    assert [m["content"] for m in stored][-2:] == ["next", "done: next"]


async def test_foreign_session_and_same_named_parent_in_another_profile_are_indistinguishable_from_unknown(client):
    from tests.tools.test_delegate_resumable_claims import _set_row
    from agent.subagents.registry import _recent_subagents

    owner_db = client.parent.persistence
    for db, parent_id in [(owner_db, "other"), (open_persistence(profile_scope()), client.parent.session_id)]:
        foreign = _parent(session_id=parent_id, db=db)
        with patch("run_agent.AIAgent", side_effect=_ScriptedModel()):
            sub, _ = _spawn(foreign, "private")
        _set_row(foreign, sub, expires_at=1)  # a foreign lookup must not even sweep a due row
        before = _db_rows(foreign)[sub]
        unknown = await client.call(session_id=client.sid, subagent_id="absent-id", text="next")
        reply = await client.call(session_id=client.sid, subagent_id=sub, text="next")
        assert reply["result"] == dict(status="rejected", subagent_id=sub, delegation_id=None,
                                      error=unknown["result"]["error"].replace("absent-id", sub))
        assert _db_rows(foreign)[sub] == before and "resume" in _recent_subagents[sub]
        if db is not owner_db:
            db.close()


@pytest.mark.parametrize("alias", [False, pytest.param(True, marks=pytest.mark.platforms("posix"))])
async def test_running_child_recommends_steer(client, tmp_path, alias):
    from agent.subagents.child_run import _register_child
    from agent.subagents.registry import _unregister_subagent

    child = SimpleNamespace(_subagent_id="active", _parent_session_id=client.parent.session_id)
    home = client.home
    if alias:
        home = tmp_path / "linked-profile"
        home.symlink_to(client.home, target_is_directory=True)
    with open_persistence(profile_scope(home=home)) as db:
        parent = _parent(db=db)
        if alias:
            # A path-only wrapper and a live handle can identify the very same store.
            parent._session_db = SimpleNamespace(db_path=home / "state.db")
            parent.persistence = None
        _register_child(child, parent, "working", owner_session_id=client.sid,
                        owner_transport=client.owner["transport"], owner_session_record=client.owner)
    try:
        reply = await client.call(session_id=client.sid, subagent_id="active", text="next")
        result = reply["result"]
        assert result["status"] == "rejected" and result["delegation_id"] is None
        assert "running" in result["error"] and "steer" in result["error"]
    finally:
        _unregister_subagent("active", agent=child)


async def test_bad_params_cold_sessions_and_foreign_selectors_fail_closed(client):
    params = dict(session_id=client.sid, subagent_id="child", text="next")
    for field in params:
        for bad in ({k: v for k, v in params.items() if k != field}, {**params, field: "  "}, {**params, field: 4}):
            reply = await client.call(**bad)
            assert reply["error"]["code"] == (4000 if client.legacy else 4001), reply
    for extra in [dict(profile=1), dict(background=False)]:
        reply = await client.call(**params, **extra)
        assert reply["error"]["code"] == (4000 if client.legacy else 4001), reply
    for override in [dict(session_id="cold"), dict(profile="default")]:
        reply = await client.call(**{**params, **override})
        assert reply["error"]["code"] == 4001, reply
    params["subagent_id"] = "  child  "
    if not client.legacy:
        with patch("gateway.session_policy.policy_for_source", return_value=SimpleNamespace(ignore_user_config=True)):
            result = (await client.call(**params))["result"]
        assert result["status"] == "rejected" and "managed worker" in result["error"]
        assert result["subagent_id"] == "child"
    client.owner["agent"] = None
    result = (await client.call(**params))["result"]
    assert result["status"] == "rejected" and result["error"]
    assert result["subagent_id"] == "child"
    assert client.owner["agent"] is None and "cold" not in client.authority.sessions


async def test_only_an_attached_transport_or_current_authorized_route_can_continue(client):
    args = dict(session_id=client.sid, subagent_id="child", text="next")
    if client.legacy:
        client.owner["transport"] = object()
        assert (await client.call(**args))["error"]["code"] == 4001
        return
    reader = AuthorityConnection(client.authority, object(), {"user_id": "owner", "capabilities": ["session:read"]})
    try:
        reply = await reader.dispatch({"id": 1, "method": "subagent.continue", "params": args})
        assert reply["error"]["message"] == "permission_denied"
    finally:
        await reader.close()
    client.parent.session_id = "other"
    assert (await client.call(**args))["error"]["message"] == "stale_generation"
    client.parent.session_id = client.sid
    client.authority.runner.session_store._entries[client.route].session_id = "replacement"
    assert (await client.call(**args))["error"]["message"] == "stale_generation"


async def test_no_inline_fallback_when_the_background_pool_is_full(client, tmp_path):
    from gateway.runtime_ownership import process_ownership
    from tests.tools.test_delegate_auto_resume import _enable
    from tests.tools.test_delegate_auto_resume_parent_wins import _limited_child
    from agent.subagents.background import dispatch_async_delegation_batch
    from agent.subagents.registry import _recent_subagents

    model = _ScriptedModel()
    with owner_scope(client.authority):
        _enable(max_concurrent_children=1, worktree_isolation=False)
        try:
            sub, _ = _limited_child(tmp_path, client.parent)
        finally:
            process_ownership.release(client.home)
    spec = _recent_subagents[sub]["resume"]
    assert _db_rows(client.parent)[sub][2]["auto_promised"] is True
    release = threading.Event()
    states_at_close = []

    def rebuild(**kwargs):
        child = model(**kwargs)
        # A concurrent retry must not be able to claim the row during teardown.
        child.close.side_effect = lambda: states_at_close.append(_db_rows(client.parent)[sub][0])
        return child

    def hold_slot():
        assert release.wait(15)
        return {"results": []}

    busy = dispatch_async_delegation_batch(goals=["hold slot"], context=None, toolsets=None,
                                           role="leaf", model="test", session_key="busy", runner=hold_slot)
    params = dict(session_id=client.sid, subagent_id=sub, text="next")
    try:
        with patch("run_agent.AIAgent", side_effect=rebuild):
            reply = await client.call(**params)
        assert reply["result"]["status"] == "rejected" and "capacity" in reply["result"]["error"]
        assert not model.turns and not client.parent._active_children
        assert states_at_close == ["claimed"]
        assert _recent_subagents[sub]["resume"] is spec
        state, _, record = _db_rows(client.parent)[sub]
        assert state == "resumable" and record["auto_promised"] is True
    finally:
        release.set()
        await asyncio.to_thread(_completion, busy["delegation_id"])
    with patch("run_agent.AIAgent", side_effect=model):
        retried = await client.call(**params)
        assert retried["result"]["status"] == "continued"
        event = await asyncio.to_thread(_completion, retried["result"]["delegation_id"])
    assert event["session_key"] == client.route and event["results"][0]["summary"] == "done: next"
    assert [turn["message"] for turn in model.turns] == ["next"]
    state, _, record = _db_rows(client.parent)[sub]
    assert state == "completed" and record["auto_promised"] is False
