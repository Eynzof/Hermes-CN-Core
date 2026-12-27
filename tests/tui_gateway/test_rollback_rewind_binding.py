"""Legacy ``tui_gateway`` tests for ``rollback.list`` (``undo_since`` / ``undo_message_id``)
and ``rollback.restore`` (``skip_history_rewind``)."""
from __future__ import annotations

from datetime import UTC, datetime
import threading
import time
from types import SimpleNamespace

from agent.checkpoints.manager import CheckpointManager
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tui_gateway import server


def _session(agent, *, cwd: str, profile_home: str, history: list | None = None, session_key: str = ""):
    return {
        "agent": agent,
        "session_key": session_key,
        "history": list(history or []),
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": False,
        "attached_images": [],
        "image_counter": 0,
        "cols": 80,
        "cwd": cwd,
        "profile_home": profile_home,
        "slash_worker": None,
        "show_reasoning": False,
        "tool_progress_mode": "all",
    }


def test_rollback_list_supports_undo_since_epoch_iso_and_undo_message_id(tmp_path):
    profile, project = tmp_path / "profile", tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    profile.mkdir(parents=True)
    (project / "app.py").write_text("v1\n", encoding="utf-8")

    mgr = CheckpointManager(enabled=True)
    start = time.time()
    token = set_hermes_home_override(str(profile))
    try:
        assert mgr.ensure_checkpoint(str(project), "before write_file") is True
    finally:
        reset_hermes_home_override(token)
    (project / "app.py").write_text("v2\n", encoding="utf-8")

    sid = "rb-list-sid"
    with open_persistence(profile_scope(home=profile)) as db:
        seed_session(db, "stored-rb-list", "desktop")
        r1 = db.messages.append("stored-rb-list", NewMessage(role="user", content="q1", timestamp=start - 60))
        db.messages.append("stored-rb-list", NewMessage(role="assistant", content="a1", timestamp=start - 59))
        r2 = db.messages.append("stored-rb-list", NewMessage(role="user", content="q2", timestamp=start))
        db.messages.append("stored-rb-list", NewMessage(role="assistant", content="a2", timestamp=start + 0.1))

    server._sessions[sid] = _session(
        SimpleNamespace(_checkpoint_mgr=mgr),
        cwd=str(project),
        profile_home=str(profile),
        session_key="stored-rb-list",
    )
    try:
        # 1. No filter params -> 100% legacy behavior (no undo_hint).
        plain = server.handle_request({"id": "1", "method": "rollback.list", "params": {"session_id": sid}})["result"]
        assert plain["enabled"] is True and len(plain["checkpoints"]) == 1
        assert "undo_hint" not in plain

        # 2. Unix float undo_since -> undo_hint lists changed files.
        by_epoch = server.handle_request(
            {"id": "2", "method": "rollback.list", "params": {"session_id": sid, "undo_since": start}}
        )["result"]
        assert by_epoch["undo_hint"]["files"] == ["app.py"]

        # 3. ISO-8601 string undo_since -> identical undo_hint.
        iso_start = datetime.fromtimestamp(start, tz=UTC).isoformat()
        by_iso = server.handle_request(
            {"id": "3", "method": "rollback.list", "params": {"session_id": sid, "undo_since": iso_start}}
        )["result"]
        assert by_iso["undo_hint"]["files"] == ["app.py"]

        # 4. Future undo_since -> no snapshots in span -> no undo_hint.
        future = server.handle_request(
            {"id": "4", "method": "rollback.list", "params": {"session_id": sid, "undo_since": start + 120}}
        )["result"]
        assert "undo_hint" not in future

        # 5. Standalone undo_message_id (no undo_since) resolves row timestamp from DB.
        by_msg = server.handle_request(
            {"id": "5", "method": "rollback.list", "params": {"session_id": sid, "undo_message_id": int(r2)}}
        )["result"]
        assert by_msg["undo_hint"]["files"] == ["app.py"]

        # 6. undo_since + undo_message_id with a kept row later than the checkpoint bounds it out.
        server._sessions[sid]["session_key"] = ""
        server._sessions[sid]["history"] = [
            {"role": "user", "content": "q1", "_row_id": int(r1), "timestamp": start - 60},
            {"role": "assistant", "content": "a1", "_row_id": int(r1) + 1, "timestamp": start + 60},
            {"role": "user", "content": "q2", "_row_id": int(r2), "timestamp": start},
        ]
        bounded = server.handle_request(
            {
                "id": "6",
                "method": "rollback.list",
                "params": {"session_id": sid, "undo_since": start, "undo_message_id": int(r2)},
            }
        )["result"]
        assert "undo_hint" not in bounded

        # 7. Invalid params fail closed with 4001.
        for bad_params, expected_field in (
            ({"undo_since": True}, "undo_since"),
            ({"undo_since": "not-a-date"}, "undo_since"),
            ({"undo_message_id": "12"}, "undo_message_id"),
            ({"undo_message_id": False}, "undo_message_id"),
        ):
            err = server.handle_request(
                {"id": "bad", "method": "rollback.list", "params": {"session_id": sid, **bad_params}}
            )["error"]
            assert err["code"] == 4001 and err["data"]["field"] == expected_field
    finally:
        server._sessions.pop(sid, None)


def test_rollback_restore_skip_history_rewind_preserves_history_while_default_rewinds(tmp_path):
    profile, project = tmp_path / "profile", tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    profile.mkdir(parents=True)
    (project / "agent.txt").write_text("orig-agent\n", encoding="utf-8")
    (project / "mine.txt").write_text("orig-mine\n", encoding="utf-8")

    mgr = CheckpointManager(enabled=True)
    token = set_hermes_home_override(str(profile))
    try:
        assert mgr.ensure_checkpoint(str(project), "before edit") is True
        cp_hash = mgr.list_checkpoints(str(project))[0]["hash"]
        (project / "agent.txt").write_text("edited-agent\n", encoding="utf-8")
        mgr.record_agent_write(str(project / "agent.txt"))
        (project / "mine.txt").write_text("hand-edit\n", encoding="utf-8")
    finally:
        reset_hermes_home_override(token)

    base_history = [
        {"role": "user", "content": "turn 1", "timestamp": time.time() - 30},
        {"role": "assistant", "content": "reply 1", "timestamp": time.time() - 29},
        {"role": "user", "content": "turn 2", "timestamp": time.time()},
        {"role": "assistant", "content": "reply 2", "timestamp": time.time() + 1},
    ]

    sid = "rb-skip-sid"
    try:
        # 1. skip_history_rewind=True in safe mode: restores agent file, preserves hand edit, keeps history!
        server._sessions[sid] = _session(
            SimpleNamespace(_checkpoint_mgr=mgr),
            cwd=str(project),
            profile_home=str(profile),
            history=list(base_history),
        )
        safe_skip = server.handle_request(
            {
                "id": "1",
                "method": "rollback.restore",
                "params": {"session_id": sid, "hash": cp_hash, "skip_history_rewind": True},
            }
        )["result"]
        assert safe_skip["success"] is True
        assert safe_skip["history_removed"] == 0
        assert (project / "agent.txt").read_text(encoding="utf-8") == "orig-agent\n"
        assert (project / "mine.txt").read_text(encoding="utf-8") == "hand-edit\n"
        assert len(server._sessions[sid]["history"]) == 4

        # 2. skip_history_rewind=True with all=True: restores hand edit too, still keeps history!
        force_skip = server.handle_request(
            {
                "id": "2",
                "method": "rollback.restore",
                "params": {"session_id": sid, "hash": cp_hash, "all": True, "skip_history_rewind": True},
            }
        )["result"]
        assert force_skip["success"] is True
        assert force_skip["history_removed"] == 0
        assert (project / "mine.txt").read_text(encoding="utf-8") == "orig-mine\n"
        assert len(server._sessions[sid]["history"]) == 4

        # 3. skip_history_rewind=False (and omitted): maintains default history rewind behavior.
        default_resp = server.handle_request(
            {
                "id": "3",
                "method": "rollback.restore",
                "params": {"session_id": sid, "hash": cp_hash, "skip_history_rewind": False},
            }
        )["result"]
        assert default_resp["success"] is True
        assert default_resp["history_removed"] == 2
        assert [m["content"] for m in server._sessions[sid]["history"]] == ["turn 1", "reply 1"]

        # 4. Non-boolean skip_history_rewind refused with 4001 before touching disk/history.
        server._sessions[sid]["history"] = list(base_history)
        for bad in ("true", "false", 1, 0, []):
            err = server.handle_request(
                {
                    "id": "4",
                    "method": "rollback.restore",
                    "params": {"session_id": sid, "hash": cp_hash, "skip_history_rewind": bad},
                }
            )["error"]
            assert err["code"] == 4001 and err["data"]["field"] == "skip_history_rewind"
            assert len(server._sessions[sid]["history"]) == 4
    finally:
        server._sessions.pop(sid, None)
