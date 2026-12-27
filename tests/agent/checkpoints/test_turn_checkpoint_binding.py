"""Tests for binding the current turn's shadow-git checkpoint onto user message ``display_metadata``
and exposing it through ``GET /api/sessions/{id}/messages`` and ``GET /api/sessions/{id}/timeline``."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.checkpoints.manager import CheckpointManager
from agent.checkpoints.turn_binding import bind_turn_checkpoint
from agent.runtime_session_store import RuntimeSessionStore
from agent.tool_executor import _ToolCallRef, _begin_tool_execution, _ensure_file_checkpoint
from agent.turn_context import _reset_per_turn_agent_state
from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tools.terminal_tool import _active_environments, _env_lock


def _make_agent(mgr: CheckpointManager, *, db=None, session_id: str | None = None,
                messages: list | None = None, user_idx: int | None = 0,
                persist_disabled: bool = False):
    return SimpleNamespace(
        _checkpoint_mgr=mgr,
        _session_db=db,
        persistence=db if db is not None and not isinstance(db, RuntimeSessionStore) else None,
        session_id=session_id,
        _session_messages=messages,
        _persist_user_message_idx=user_idx,
        _persist_disabled=persist_disabled,
        _turn_checkpoint_bound=False,
        quiet_mode=True,
        verbose_logging=False,
        log_prefix_chars=80,
        tool_progress_callback=None,
        tool_start_callback=None,
        _touch_activity=lambda *_: None,
    )


def test_file_checkpoint_binds_user_display_metadata_preserves_api_content_and_exposes_via_api(
    tmp_path, monkeypatch
):
    """First file checkpoint in a turn merges ``display_metadata['checkpoint']`` onto the turn's user
    row without wiping ``api_content`` or existing metadata, stays pinned across later tool iterations
    of the same turn, and is returned by both ``/messages`` and ``/timeline``."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    target_file = project / "app.py"
    target_file.write_text("print('v1')\n", encoding="utf-8")

    from hermes_cli.web_routers.sessions import manage_router

    app = FastAPI()
    app.include_router(manage_router)

    with open_persistence(profile_scope(home=home)) as db:
        sid = "cp-bind-session"
        seed_session(db, sid, "desktop")
        # Turn 1: no file edits (no checkpoint bound).
        t1_id = db.messages.append(
            sid, NewMessage(role="user", content="explain architecture", timestamp=100.0)
        )
        db.messages.append(sid, NewMessage(role="assistant", content="summary", timestamp=101.0))
        # Turn 2: has existing display_metadata + api_content sidecar.
        t2_id = db.messages.append(
            sid,
            NewMessage(
                role="user",
                content="update app.py",
                api_content="update app.py\n\n<memory>remembered</memory>",
                display_metadata={"typed_ask": "update app.py"},
                timestamp=200.0,
            ),
        )

        user_msg = {
            "role": "user",
            "content": "update app.py",
            "_row_id": int(t2_id),
            "display_metadata": {"typed_ask": "update app.py"},
        }
        messages = [
            {"role": "user", "content": "explain architecture", "_row_id": int(t1_id)},
            {"role": "assistant", "content": "summary"},
            user_msg,
        ]

        mgr = CheckpointManager(enabled=True)
        agent = _make_agent(mgr, db=db, session_id=sid, messages=messages, user_idx=2)

        _ensure_file_checkpoint(agent, "write_file", {"path": str(target_file)}, "local-task")
        first_cp = mgr.last_checkpoint_for(str(project))
        assert first_cp is not None
        assert user_msg["display_metadata"]["checkpoint"] == first_cp
        assert user_msg["display_metadata"]["typed_ask"] == "update app.py"

        # Iteration 2 of the SAME user turn edits again and takes a newer checkpoint:
        # the turn binding must stay pinned to the FIRST (pre-turn) checkpoint.
        target_file.write_text("print('v2')\n", encoding="utf-8")
        mgr.new_turn()
        _ensure_file_checkpoint(agent, "patch", {"path": str(target_file)}, "local-task")
        second_cp = mgr.last_checkpoint_for(str(project))
        assert second_cp is not None and second_cp["hash"] != first_cp["hash"]
        assert user_msg["display_metadata"]["checkpoint"] == first_cp

        # Stored row keeps api_content intact (prompt-cache safe) and merges checkpoint.
        stored_rows = db.messages.read_transcript(sid)
        t2_row = next(r for r in stored_rows if r.id == t2_id)
        assert t2_row.api_content == "update app.py\n\n<memory>remembered</memory>"
        assert t2_row.display_metadata == {
            "typed_ask": "update app.py",
            "checkpoint": first_cp,
        }

        # Verify REST APIs: /messages and /timeline.
        with TestClient(app) as client:
            msgs_resp = client.get(f"/api/sessions/{sid}/messages")
            assert msgs_resp.status_code == 200
            wire_msgs = msgs_resp.json()["messages"]
            wire_t1 = next(m for m in wire_msgs if m["id"] == int(t1_id))
            wire_t2 = next(m for m in wire_msgs if m["id"] == int(t2_id))
            assert wire_t1.get("display_metadata") is None
            assert wire_t2["display_metadata"]["checkpoint"] == first_cp
            assert wire_t2["display_metadata"]["typed_ask"] == "update app.py"

            tl_resp = client.get(f"/api/sessions/{sid}/timeline")
            assert tl_resp.status_code == 200
            entries = tl_resp.json()["entries"]
            assert len(entries) == 2
            # Unbound entry stays lean without extra keys.
            assert entries[0] == {"row_id": int(t1_id), "preview": "explain architecture", "timestamp": 100.0}
            # Bound entry exposes checkpoint directly and in display_metadata.
            assert entries[1]["row_id"] == int(t2_id)
            assert entries[1]["checkpoint"] == first_cp
            assert entries[1]["display_metadata"] == {"checkpoint": first_cp}


def test_reused_unchanged_checkpoint_and_destructive_terminal_bind_new_turn(tmp_path, monkeypatch):
    """When a new turn's preflight hits an unchanged working tree (``ensure_checkpoint`` returns False),
    the existing checkpoint hash is still bound to the new turn's user message, including for destructive
    terminal commands."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    project = tmp_path / "proj"
    project.mkdir()
    (project / ".git").mkdir()
    f = project / "data.txt"
    f.write_text("seed\n", encoding="utf-8")

    with open_persistence(profile_scope(home=home)) as db:
        sid = "cp-reuse-session"
        seed_session(db, sid, "desktop")
        r1 = db.messages.append(sid, NewMessage(role="user", content="turn 1", timestamp=10.0))
        r2 = db.messages.append(sid, NewMessage(role="user", content="turn 2", timestamp=20.0))

        mgr = CheckpointManager(enabled=True)
        # Turn 1 creates the first checkpoint (but does not modify files).
        u1 = {"role": "user", "content": "turn 1", "_row_id": int(r1)}
        agent = _make_agent(mgr, db=db, session_id=sid, messages=[u1], user_idx=0)
        _ensure_file_checkpoint(agent, "write_file", {"path": str(f)}, "local-task")
        cp1 = mgr.last_checkpoint_for(str(project))
        assert cp1 is not None and u1["display_metadata"]["checkpoint"] == cp1

        # Turn 2 runs a destructive terminal command on the unchanged tree -> reuses cp1.
        mgr.new_turn()
        u2 = {"role": "user", "content": "turn 2", "_row_id": int(r2)}
        agent._session_messages = [u1, u2]
        agent._persist_user_message_idx = 1
        agent._turn_checkpoint_bound = False

        ref = _ToolCallRef("terminal", {"command": "rm -f data.txt", "workdir": str(project)}, "local-task", "c1", [])
        _begin_tool_execution(agent, ref, None)

        assert u2["display_metadata"]["checkpoint"]["hash"] == cp1["hash"]
        assert u2["display_metadata"]["checkpoint"]["cwd"] == str(project.resolve())
        stored = {r.id: r for r in db.messages.read_transcript(sid)}
        assert stored[r2].display_metadata["checkpoint"]["hash"] == cp1["hash"]


def test_turn_checkpoint_binding_persists_via_runtime_session_store(tmp_path, monkeypatch):
    """Managed worker agents write through ``RuntimeSessionStore`` -> ``session.message_display_metadata``."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    project = tmp_path / "worker-proj"
    project.mkdir()
    (project / ".git").mkdir()
    target = project / "main.py"
    target.write_text("x = 1\n", encoding="utf-8")

    with open_persistence(profile_scope(home=home)) as db:
        sid = "worker-cp-sid"
        seed_session(db, sid, "desktop")
        row_id = db.messages.append(
            sid,
            NewMessage(role="user", content="edit main", api_content="edit main\n[ctx]", timestamp=50.0),
        )
        scope = dict(
            epoch=db.runtime.begin_epoch(instance_id="owner"),
            execution_id="w-cp",
            session_id=sid,
            generation=0,
        )
        db.worker_executions.register(**scope, kind="compute", adoption_secret="secret")
        worker_store = RuntimeSessionStore(
            lambda _method, **p: db.worker_executions.persist_operation(**p),
            scope,
            tmp_path / "outbox",
        )
        try:
            u = {"role": "user", "content": "edit main", "_row_id": int(row_id)}
            mgr = CheckpointManager(enabled=True)
            agent = _make_agent(mgr, db=worker_store, session_id=sid, messages=[u], user_idx=0)
            _ensure_file_checkpoint(agent, "write_file", {"path": str(target)}, "local-task")
            assert worker_store.failure is None
        finally:
            worker_store.close()

        row = db.messages.read_transcript(sid)[0]
        assert row.api_content == "edit main\n[ctx]"
        assert row.display_metadata["checkpoint"]["hash"] == mgr.last_checkpoint_for(str(project))["hash"]


def test_turn_checkpoint_binding_is_silent_noop_when_disabled_or_container_or_no_db(tmp_path, monkeypatch):
    """Disabled checkpoints, container backends, missing DB/session_id, and persist errors never raise."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    project = tmp_path / "noop-proj"
    project.mkdir()
    (project / ".git").mkdir()
    target = project / "a.txt"
    target.write_text("hi\n", encoding="utf-8")

    # 1. Checkpoints disabled -> zero metadata mutation, zero checkpoint store created.
    u_disabled = {"role": "user", "content": "edit", "_row_id": 1}
    disabled_agent = _make_agent(CheckpointManager(enabled=False), messages=[u_disabled], user_idx=0)
    _ensure_file_checkpoint(disabled_agent, "write_file", {"path": str(target)}, "local-task")
    assert "display_metadata" not in u_disabled
    assert not (home / "checkpoints").exists()

    # 2. Container backend -> skipped silently.
    class FakeDockerEnvironment:
        pass

    task_id = "docker-bind-task"
    with _env_lock:
        monkeypatch.setitem(_active_environments, task_id, FakeDockerEnvironment())
    u_docker = {"role": "user", "content": "edit", "_row_id": 1}
    docker_agent = _make_agent(CheckpointManager(enabled=True), messages=[u_docker], user_idx=0)
    _ensure_file_checkpoint(docker_agent, "write_file", {"path": str(target)}, task_id)
    assert "display_metadata" not in u_docker

    # 3. Failing DB merger never blocks tool execution.
    class _BrokenDB:
        def merge_message_display_metadata(self, *_args, **_kwargs):
            raise RuntimeError("db unavailable")

    u_broken = {"role": "user", "content": "edit", "_row_id": 7}
    broken_mgr = CheckpointManager(enabled=True)
    broken_agent = _make_agent(broken_mgr, db=_BrokenDB(), session_id="s-broken", messages=[u_broken], user_idx=0)
    broken_agent.persistence = None
    _ensure_file_checkpoint(broken_agent, "write_file", {"path": str(target)}, "local-task")
    assert u_broken["display_metadata"]["checkpoint"]["hash"]
    assert bind_turn_checkpoint(broken_agent, str(project)) is False

    # 4. _reset_per_turn_agent_state clears _turn_checkpoint_bound for the next user turn.
    reset_stub = SimpleNamespace(
        _turn_checkpoint_bound=True,
        _tool_guardrails=SimpleNamespace(reset_for_turn=lambda: None),
        _memory_store=None,
        api_mode="anthropic_messages",
        _compression_warning=None,
        max_iterations=5,
        iteration_budget=None,
        run_budget_seconds=None,
    )
    _reset_per_turn_agent_state(reset_stub)
    assert reset_stub._turn_checkpoint_bound is False
