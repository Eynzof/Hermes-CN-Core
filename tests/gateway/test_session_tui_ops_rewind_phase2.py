"""Cross-platform tests for canonical ``gateway/session_tui_ops.py`` ``rollback.list``
(ISO ``undo_since`` + standalone ``undo_message_id``) and ``rollback.restore`` (``skip_history_rewind``)."""
from __future__ import annotations

from datetime import UTC, datetime
import time
from types import SimpleNamespace

import pytest

from agent.checkpoints.manager import CheckpointManager
from gateway import run as gateway_run, session_local
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import initialize_session_authority
from gateway.session_contract import SessionActor
from gateway.session_controls import AuthorityConnection
from persistence.conversation.messages import NewMessage


@pytest.mark.asyncio
async def test_canonical_rollback_list_and_restore_skip_history_rewind(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (work / ".git").mkdir(parents=True)
    (work / "agent.txt").write_text("orig-a\n", encoding="utf-8")
    (work / "mine.txt").write_text("orig-m\n", encoding="utf-8")

    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {"checkpoints": {"enabled": True}})
    monkeypatch.setattr(session_local, "local_session_info", lambda *a: {})

    store = SessionStore(home / "sessions", GatewayConfig())
    try:
        runner = SimpleNamespace(
            session_store=store,
            _session_db=store.persistence,
            adapters={},
            _draining=False,
            _cached_agent_for=lambda *a, **k: None,
            _evict_cached_agent=lambda *a, **k: None,
        )
        runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
        authority = await initialize_session_authority(runner, profile_id=str(home), instance_id="canon")
        actor = SessionActor(
            "owner", str(home), frozenset({"session:create", "session:read", "session:control"}), "sock"
        )
        ref = session_local.create_local_session(
            authority,
            actor,
            dict(
                request_id="rb-p2",
                source="gui",
                cwd=str(work),
                model="frozen",
                toolsets=[],
                checkpoints=True,
            ),
        )
        sid = ref.session_id
        physical = authority.persistence.bindings.receipt(sid).entry["session_id"]

        start = time.time()
        mgr = CheckpointManager(enabled=True)
        assert mgr.ensure_checkpoint(str(work), "before edit") is True
        cp_hash = mgr.list_checkpoints(str(work))[0]["hash"]
        (work / "agent.txt").write_text("edited-a\n", encoding="utf-8")
        mgr.record_agent_write(str(work / "agent.txt"))
        (work / "mine.txt").write_text("hand-m\n", encoding="utf-8")

        db = authority.persistence
        db.messages.append(physical, NewMessage(role="user", content="first", timestamp=start - 60))
        db.messages.append(physical, NewMessage(role="assistant", content="first-reply", timestamp=start - 59))
        turn2_id = db.messages.append(physical, NewMessage(role="user", content="second", timestamp=start))
        db.messages.append(physical, NewMessage(role="assistant", content="second-reply", timestamp=start + 1))

        conn = AuthorityConnection(authority, object(), {"user_id": "owner"})
        conn.actor = actor
        try:
            # 1. rollback.list with ISO-8601 undo_since
            iso_since = datetime.fromtimestamp(start, tz=UTC).isoformat()
            listed_iso = await conn.dispatch(
                {"id": 1, "method": "rollback.list", "params": {"session_id": sid, "undo_since": iso_since}}
            )
            assert listed_iso["result"]["undo_hint"]["files"] == ["agent.txt", "mine.txt"], listed_iso

            # 2. rollback.list with standalone undo_message_id (no undo_since)
            listed_msg = await conn.dispatch(
                {"id": 2, "method": "rollback.list", "params": {"session_id": sid, "undo_message_id": int(turn2_id)}}
            )
            assert listed_msg["result"]["undo_hint"]["files"] == ["agent.txt", "mine.txt"], listed_msg

            # 3. Invalid undo_since rejected
            bad_iso = await conn.dispatch(
                {"id": 3, "method": "rollback.list", "params": {"session_id": sid, "undo_since": "invalid-ts"}}
            )
            assert bad_iso["error"]["code"] == 4001

            # 4. rollback.restore with skip_history_rewind=True (safe mode) -> files restored, history untouched!
            restored_skip = await conn.dispatch(
                {
                    "id": 4,
                    "method": "rollback.restore",
                    "params": {"session_id": sid, "hash": cp_hash, "skip_history_rewind": True},
                }
            )
            assert restored_skip["result"]["success"] is True, restored_skip
            assert restored_skip["result"]["history_removed"] == 0
            assert (work / "agent.txt").read_text(encoding="utf-8") == "orig-a\n"
            assert (work / "mine.txt").read_text(encoding="utf-8") == "hand-m\n"
            assert len(db.messages.read_transcript(physical)) == 4

            # 5. rollback.restore with skip_history_rewind=True + all=True -> forces hand edit, still keeps history!
            restored_force = await conn.dispatch(
                {
                    "id": 5,
                    "method": "rollback.restore",
                    "params": {"session_id": sid, "hash": cp_hash, "all": True, "skip_history_rewind": True},
                }
            )
            assert restored_force["result"]["success"] is True, restored_force
            assert restored_force["result"]["history_removed"] == 0
            assert (work / "mine.txt").read_text(encoding="utf-8") == "orig-m\n"
            assert len(db.messages.read_transcript(physical)) == 4

            # 6. Non-bool skip_history_rewind rejected with 4001
            bad_skip = await conn.dispatch(
                {
                    "id": 6,
                    "method": "rollback.restore",
                    "params": {"session_id": sid, "hash": cp_hash, "skip_history_rewind": "yes"},
                }
            )
            assert bad_skip["error"]["code"] == 4001

            # 7. Default (skip_history_rewind omitted) still rewinds the newest turn.
            restored_default = await conn.dispatch(
                {"id": 7, "method": "rollback.restore", "params": {"session_id": sid, "hash": cp_hash}}
            )
            assert "result" in restored_default and restored_default["result"]["success"] is True, restored_default
            assert restored_default["result"]["history_removed"] == 2
            assert [r.content for r in db.messages.read_transcript(physical)] == ["first", "first-reply"]
        finally:
            await conn.close()
    finally:
        store.close_all_db_handles()
