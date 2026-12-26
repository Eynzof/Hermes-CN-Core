"""Per-chat YOLO takes effect immediately without restart, stays isolated to its chat, and is remembered."""

from types import SimpleNamespace

import pytest

from approval import context as approval_context
from approval import gate
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import initialize_session_authority
from gateway.session_controls import AuthorityConnection
from gateway.session_local import create_local_session
from tui_gateway import server


@pytest.mark.asyncio
async def test_canonical_per_chat_yolo_is_immediate_isolated_live_broadcast_and_remembered(tmp_path, monkeypatch):
    from gateway import run

    monkeypatch.setattr(run, "_load_gateway_config", lambda *_a, **_k: {"platform_toolsets": {"cli": [], "desktop": []}})
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    for var in ("HERMES_CRON_SESSION", "HERMES_YOLO_MODE", "HERMES_INTERACTIVE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")

    def make_runner():
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        r = SimpleNamespace(
            session_store=store,
            async_session_store=SimpleNamespace(
                lookup_by_session_key=lambda key: _async_val(store.lookup_by_session_key(key)),
            ),
            _session_db=store.persistence,
            adapters={},
            _draining=False,
            _cached_agent_for=lambda _k: None,
        )
        r._adapter_for_source = lambda src: r.adapters.get(src.platform)
        return r

    async def _async_val(val):
        return val

    runner = make_runner()
    authority = await initialize_session_authority(runner, profile_id="fixture", instance_id="inst-1")
    conn = AuthorityConnection(
        authority,
        object(),
        {
            "user_id": "owner",
            "profile_id": "fixture",
            "instance_id": "inst-1",
            "capabilities": ["session:create", "session:read", "session:control", "session:approve"],
        },
    )
    params = {"source": "gui", "cwd": str(tmp_path), "model": "frozen", "toolsets": []}
    chat_a = create_local_session(authority, conn.actor, {**params, "request_id": "chat-a"})
    chat_b = create_local_session(authority, conn.actor, {**params, "request_id": "chat-b"})
    route_a = authority.sessions[chat_a.session_id].route
    route_b = authority.sessions[chat_b.session_id].route
    events_a: list[dict] = []
    events_b: list[dict] = []
    authority.sessions[chat_a.session_id].event_stream.observers.add(events_a.append)
    authority.sessions[chat_b.session_id].event_stream.observers.add(events_b.append)

    def _yolo_frames(frames: list[dict]) -> list[dict]:
        return [
            e["params"]["payload"]
            for e in frames
            if (e.get("params") or {}).get("type") == "session.info"
            and "yolo" in ((e.get("params") or {}).get("payload") or {})
        ]

    try:
        # Both start OFF; explicit toggle on chat A takes effect immediately without restart.
        res_on = await conn.dispatch({
            "id": 1,
            "method": "config.set",
            "params": {"key": "yolo", "session_id": chat_a.session_id, "value": "1"},
        })
        assert res_on["result"] == {"key": "yolo", "value": "1", "scope": "session"}
        get_a = await conn.dispatch({"id": 10, "method": "config.get", "params": {"key": "yolo", "session_id": chat_a.session_id}})
        get_b = await conn.dispatch({"id": 11, "method": "config.get", "params": {"key": "yolo", "session_id": chat_b.session_id}})
        assert get_a["result"] == {"key": "yolo", "value": "1", "scope": "session"}
        assert get_b["result"] == {"key": "yolo", "value": "0", "scope": "session"}
        assert gate.is_session_yolo_enabled(route_a) is True
        assert gate.is_session_yolo_enabled(route_b) is False

        # Immediate live session.info broadcast ONLY for chat A.
        info_a = _yolo_frames(events_a)
        info_b = _yolo_frames(events_b)
        assert info_a and info_a[-1]["yolo"] is True
        assert info_b == []

        # Guard check honours chat A immediately (no prompt) while chat B still prompts.
        tok_a = approval_context.set_current_session_key(route_a)
        try:
            assert gate.check_all_command_guards("rm -rf build/", "local")["approved"] is True
        finally:
            approval_context.reset_current_session_key(tok_a)

        prompted_b = []
        gate.register_gateway_notify(route_b, lambda data: (prompted_b.append(data), gate.resolve_gateway_approval(route_b, "deny")))
        tok_b = approval_context.set_current_session_key(route_b)
        try:
            assert gate.check_all_command_guards("rm -rf build/", "local")["approved"] is False
            assert len(prompted_b) == 1
        finally:
            approval_context.reset_current_session_key(tok_b)
            gate.unregister_gateway_notify(route_b)

        # Persisted on SessionEntry without restarting: a cold owner reports chat A=True, chat B=False.
        assert runner.session_store.lookup_by_session_key(route_a).yolo is True
        assert runner.session_store.lookup_by_session_key(route_b).yolo is None
        gate.clear_session(route_a)
        cold_runner = make_runner()
        cold = await initialize_session_authority(cold_runner, profile_id="fixture", instance_id="inst-2")
        from gateway.session_local import local_session_info
        from gateway.session_contract import SessionRef
        assert local_session_info(cold, SessionRef("fixture", chat_a.session_id))["yolo"] is True
        assert local_session_info(cold, SessionRef("fixture", chat_b.session_id))["yolo"] is False

        # Flip without explicit value toggles chat A back OFF immediately and broadcasts yolo=False.
        res_flip = await conn.dispatch({
            "id": 2,
            "method": "config.set",
            "params": {"key": "yolo", "session_id": chat_a.session_id},
        })
        assert res_flip["result"] == {"key": "yolo", "value": "0", "scope": "session"}
        assert gate.is_session_yolo_enabled(route_a) is False
        info_a_after = _yolo_frames(events_a)
        assert info_a_after[-1]["yolo"] is False
    finally:
        await conn.close()
        gate.clear_session(route_a)
        gate.clear_session(route_b)


def test_standalone_per_chat_yolo_toggles_without_restart_and_isolates_other_chats(monkeypatch):
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    sid_a, sid_b = "sid-yolo-a", "sid-yolo-b"
    key_a, key_b = "key-yolo-a", "key-yolo-b"
    with server._sessions_lock:
        server._sessions[sid_a] = {"session_key": key_a, "history": []}
        server._sessions[sid_b] = {"session_key": key_b, "history": []}
    try:
        # Omitted value flips chat A ON without touching chat B.
        r1 = server.handle_request({"id": "1", "method": "config.set", "params": {"key": "yolo", "session_id": sid_a}})
        assert r1["result"] == {"key": "yolo", "value": "1", "scope": "session"}
        assert gate.is_session_yolo_enabled(key_a) is True
        assert gate.is_session_yolo_enabled(key_b) is False

        # Omitted value again flips chat A back OFF.
        r2 = server.handle_request({"id": "2", "method": "config.set", "params": {"key": "yolo", "session_id": sid_a}})
        assert r2["result"] == {"key": "yolo", "value": "0", "scope": "session"}
        assert gate.is_session_yolo_enabled(key_a) is False
    finally:
        with server._sessions_lock:
            server._sessions.pop(sid_a, None)
            server._sessions.pop(sid_b, None)
        gate.clear_session(key_a)
        gate.clear_session(key_b)
