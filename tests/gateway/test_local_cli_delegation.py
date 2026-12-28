"""P-212: Canonical Gateway CLI delegation tracking, cross-turn delivery, and multi-profile isolation.

Verifies that canonical local-viewer turns wire ``tui_gateway.cli_delegation.tracker`` through
``TurnRunner.combined_tool_start_callback`` / ``combined_tool_complete_callback`` and
``gateway.local_desktop_ui`` sinks without breaking existing ``agent.terminal.output`` /
``terminal.close`` callbacks, legacy ``tui_gateway`` sidecar hooks, or multi-profile isolation.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway import local_desktop_ui, local_viewer_events
from gateway.config import Platform
from gateway.run_turn_runner import TurnRunner
from gateway.session_events import SessionEvents
from terminal_backends.process_registry import process_registry
from tests.waiting import wait_until
from tools import terminal_output_stream
from tui_gateway import cli_delegation, server as tui_server
from tui_gateway.contracts.registry import EVENTS


@dataclass
class _FakeProcess:
    id: str
    session_key: str
    exited: bool = False
    exit_code: int | None = None
    completion_reason: str = "exited"
    output_buffer: str = ""
    pid: int = 4242


def _make_turn(
    *,
    authority,
    session_id: str,
    session_key: str,
    platform: Platform = Platform.LOCAL,
    generation: int = 1,
    published: list | None = None,
):
    published = published if published is not None else []
    turn = object.__new__(TurnRunner)
    turn._ctx = SimpleNamespace(
        source=SimpleNamespace(platform=platform, chat_id=session_id),
        mute_notification_reply=False,
        scheduled_heartbeat=False,
        streaming_tts_consumer_holder=[None],
        stream_consumer_holder=[None],
        interim_assistant_messages_enabled=False,
        user_config={},
        resolve_display_setting=lambda *_a: None,
        _run_still_current=lambda: True,
        _voice_ack_guild=[None],
        _native_slack_task_cards=False,
        progress_mode="all",
        session_id=f"phys-{session_id}",
        session_key=session_key,
        progress_queue=None,
        _live_status_adapter=None,
        _live_status_mode="off",
        log_queue=None,
    )
    turn._runner = SimpleNamespace(config=None, _delivery_adapter_for=lambda _source: None)
    turn._approval_owner = (authority, session_id, generation)
    turn._publish_execution = lambda kind, payload: published.append((kind, payload)) or True
    turn._publish_api_tool = lambda *_a, **_k: None
    turn._schedule = lambda coro, _message: coro.close()
    return turn, published


@pytest.fixture
def isolated_delegation_env(monkeypatch):
    monkeypatch.setattr(local_desktop_ui, "_turns", {})
    monkeypatch.setattr(local_desktop_ui, "_preview_bridge", {})
    monkeypatch.setattr(local_desktop_ui, "_tour_bridge", {})
    monkeypatch.setattr(local_desktop_ui, "_process_routes", {})
    monkeypatch.setattr(local_desktop_ui, "_workspace_routes", {})
    monkeypatch.setattr(local_desktop_ui, "_emitter_installed", False)
    monkeypatch.setattr(local_desktop_ui, "_process_sinks_installed", False)
    monkeypatch.setattr(process_registry, "on_output", None)
    monkeypatch.setattr(process_registry, "on_close", None)
    monkeypatch.setattr(terminal_output_stream, "_sink", None)

    processes: dict[str, _FakeProcess] = {}
    monkeypatch.setattr(
        cli_delegation.DelegationTracker,
        "_lookup_process",
        staticmethod(lambda psid: processes.get(psid or "")),
    )

    prev_emit = cli_delegation.tracker._emit
    prev_alive = cli_delegation.tracker._is_alive
    cli_delegation.tracker.reset()
    cli_delegation.tracker.configure(emit=None, is_alive=None)
    yield processes
    cli_delegation.tracker.reset()
    cli_delegation.tracker.configure(emit=prev_emit, is_alive=prev_alive)


def _attach_observer(stream: SessionEvents) -> list[dict]:
    frames: list[dict] = []
    stream.observers.add(frames.append)
    return frames


def _event_params(frames: list[dict], event_type: str) -> list[dict]:
    return [f["params"] for f in frames if f["params"]["type"] == event_type]


def test_canonical_background_cli_delegation_streams_across_turns_and_completes(
    isolated_delegation_env, monkeypatch
):
    """Canonical local viewer emits started -> cross-turn output -> completed after turn ends."""
    monkeypatch.setattr(cli_delegation, "FLUSH_INTERVAL_S", 0.02)
    processes = isolated_delegation_env

    stream = SessionEvents()
    stream.execution = {"admission_id": "turn-1", "execution_generation": 1}
    frames = _attach_observer(stream)
    live = SimpleNamespace(event_stream=stream, tool_progress_mode=None)
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"canon-1": live},
        executing={"canon-1": 1},
    )
    turn, published = _make_turn(
        authority=authority,
        session_id="canon-1",
        session_key="agent:main:local:dm:1",
        generation=1,
    )
    agent = SimpleNamespace(_interrupt_requested=False)
    tokens = local_viewer_events.wire(turn, agent)

    cmd = (
        'codex exec -m gpt-6.3-astra --effort high --sandbox workspace-write '
        '--json -o codex_last_msg.txt "你现在是执行开发者，修复 canonical 追踪"'
    )
    args = {"command": cmd, "background": True, "pty": True, "workdir": "/repo"}
    turn.combined_tool_start_callback("call-bg-1", "terminal", args)

    started = _event_params(frames, "delegation.cli.started")
    assert len(started) == 1
    assert started[0]["session_id"] == "canon-1"
    assert "execution_generation" not in started[0]
    assert started[0]["payload"]["agent"] == "codex"
    assert started[0]["payload"]["execution"] == "background"
    assert started[0]["payload"]["prompt_excerpt"] == "你现在是执行开发者，修复 canonical 追踪"
    EVENTS["delegation.cli.started"].payload.model_validate(started[0]["payload"])

    proc = _FakeProcess(id="proc_bg_01", session_key="agent:main:local:dm:1")
    processes[proc.id] = proc
    turn.combined_tool_complete_callback(
        "call-bg-1",
        "terminal",
        args,
        json.dumps({"output": "Background process started", "session_id": proc.id, "exit_code": 0}),
    )
    assert _event_params(frames, "delegation.cli.completed") == []

    # Turn 1 ends and a later Turn 2 claims execution generation 2.
    local_viewer_events.restore(agent, tokens)
    authority.executing["canon-1"] = 2
    stream.execution = {"admission_id": "turn-2", "execution_generation": 2}

    line1 = '{"type":"thread.started","thread_id":"th-99","cwd":"/repo"}\n'
    line2 = '{"type":"item.completed","item":{"type":"agent_message","text":"Patching gateway"}}\n'
    proc.output_buffer += line1 + line2
    process_registry.on_output(proc, line1)
    process_registry.on_output(proc, line2)

    assert wait_until(lambda: len(_event_params(frames, "delegation.cli.output")) >= 1, timeout=2.0)
    # Existing agent.terminal.output still works alongside CLI delegation.
    term_outs = _event_params(frames, "agent.terminal.output")
    assert len(term_outs) == 2
    assert term_outs[0]["payload"] == {"process_id": proc.id, "chunk": line1}

    out_frame = _event_params(frames, "delegation.cli.output")[0]
    assert "execution_generation" not in out_frame and "admission_id" not in out_frame
    assert out_frame["payload"]["delegation_id"] == "call-bg-1"
    assert out_frame["payload"]["process_session_id"] == proc.id
    assert any(ev["kind"] == "init" and ev["session_id"] == "th-99" for ev in out_frame["payload"]["events"])
    assert any(ev["kind"] == "text" and ev["text"] == "Patching gateway" for ev in out_frame["payload"]["events"])
    EVENTS["delegation.cli.output"].payload.model_validate(out_frame["payload"])

    # Process exits cross-turn.
    final_line = '{"type":"turn.completed","usage":{"input_tokens":40,"output_tokens":15}}\n'
    proc.output_buffer += final_line
    process_registry.on_output(proc, final_line)
    proc.exited = True
    proc.exit_code = 0

    assert wait_until(lambda: len(_event_params(frames, "delegation.cli.completed")) == 1, timeout=2.0)
    completed = _event_params(frames, "delegation.cli.completed")[0]
    assert "execution_generation" not in completed and "admission_id" not in completed
    cp = completed["payload"]
    assert cp["delegation_id"] == "call-bg-1"
    assert cp["agent"] == "codex"
    assert cp["status"] == "completed"
    assert cp["exit_code"] == 0
    assert isinstance(cp["duration_s"], float) and cp["duration_s"] >= 0
    assert cp["result"]["session_id"] == "th-99"
    assert cp["result"]["input_tokens"] == 40
    assert cp["result"]["output_tokens"] == 15
    EVENTS["delegation.cli.completed"].payload.model_validate(cp)

    # Watcher cleans up state and exits cleanly without leaking threads.
    assert wait_until(lambda: cli_delegation.tracker._watcher is None, timeout=2.0)
    assert cli_delegation.tracker._entries == {}
    assert cli_delegation.tracker._by_process == {}
    assert [k for k, _ in published] == ["tool.start", "tool.complete"]


def test_canonical_foreground_delegation_streams_and_completes(isolated_delegation_env, monkeypatch):
    """Foreground terminal chunks reach delegation.cli.output before tool.complete closes the card."""
    monkeypatch.setattr(cli_delegation, "FLUSH_INTERVAL_S", 0.02)

    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"canon-fg": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(authority=authority, session_id="canon-fg", session_key="agent:main:local:dm:fg")

    args = {"command": "dsh headless --json --approval-policy never 'Check parser'", "workdir": "/proj"}
    turn.combined_tool_start_callback("call-fg-1", "terminal", args)
    assert terminal_output_stream.has_foreground_output_sink()

    terminal_output_stream.emit_foreground_output(
        "call-fg-1", '{"type":"session","sessionId":"session-fg","cwd":"/proj"}\n'
    )
    assert wait_until(lambda: len(_event_params(frames, "delegation.cli.output")) >= 1, timeout=2.0)
    assert _event_params(frames, "delegation.cli.output")[0]["payload"]["events"] == [
        {"kind": "init", "session_id": "session-fg", "workdir": "/proj"}
    ]

    turn.combined_tool_complete_callback(
        "call-fg-1",
        "terminal",
        args,
        json.dumps({
            "output": (
                '{"type":"session","sessionId":"session-fg","cwd":"/proj"}\n'
                '{"type":"final","sessionId":"session-fg","reason":{"kind":"completed"},"text":"OK"}\n'
            ),
            "exit_code": 0,
            "error": None,
        }),
    )
    completed = _event_params(frames, "delegation.cli.completed")
    assert len(completed) == 1
    assert completed[0]["payload"]["agent"] == "dsh"
    assert completed[0]["payload"]["status"] == "completed"
    assert completed[0]["payload"]["result"]["session_id"] == "session-fg"
    assert wait_until(lambda: cli_delegation.tracker._watcher is None, timeout=2.0)


def test_multiplex_same_session_id_and_tool_call_id_never_cross_stream(
    isolated_delegation_env, monkeypatch
):
    """Two profiles sharing the exact same session_id and tool_call_id stay strictly isolated."""
    monkeypatch.setattr(cli_delegation, "FLUSH_INTERVAL_S", 0.02)
    processes = isolated_delegation_env

    stream_a, stream_b = SessionEvents(), SessionEvents()
    frames_a, frames_b = _attach_observer(stream_a), _attach_observer(stream_b)
    auth_a = SimpleNamespace(
        profile_id="/profiles/alpha",
        sessions={"same-sid": SimpleNamespace(event_stream=stream_a, tool_progress_mode=None)},
    )
    auth_b = SimpleNamespace(
        profile_id="/profiles/beta",
        sessions={"same-sid": SimpleNamespace(event_stream=stream_b, tool_progress_mode=None)},
    )
    turn_a, _ = _make_turn(authority=auth_a, session_id="same-sid", session_key="agent:alpha:local:dm:1")
    turn_b, _ = _make_turn(authority=auth_b, session_id="same-sid", session_key="agent:beta:local:dm:1")

    args_a = {"command": "dsh headless --json 'Task Alpha'", "background": True}
    args_b = {"command": "gemini -p 'Task Beta' -o stream-json", "background": True}
    # Both profiles reuse the same tool_call_id ("call-shared") simultaneously.
    turn_a.combined_tool_start_callback("call-shared", "terminal", args_a)
    turn_b.combined_tool_start_callback("call-shared", "terminal", args_b)

    proc_a = _FakeProcess(id="proc_alpha", session_key="agent:alpha:local:dm:1")
    proc_b = _FakeProcess(id="proc_beta", session_key="agent:beta:local:dm:1")
    processes[proc_a.id] = proc_a
    processes[proc_b.id] = proc_b

    turn_a.combined_tool_complete_callback(
        "call-shared", "terminal", args_a, {"session_id": proc_a.id, "exit_code": 0}
    )
    turn_b.combined_tool_complete_callback(
        "call-shared", "terminal", args_b, {"session_id": proc_b.id, "exit_code": 0}
    )

    process_registry.on_output(proc_a, '{"type":"text","text":"ALPHA_ONLY"}\n')
    process_registry.on_output(proc_b, '{"type":"message","role":"assistant","content":"BETA_ONLY"}\n')

    assert wait_until(
        lambda: len(_event_params(frames_a, "delegation.cli.output")) >= 1
        and len(_event_params(frames_b, "delegation.cli.output")) >= 1,
        timeout=2.0,
    )
    assert all("BETA_ONLY" not in f["payload"]["chunk"] for f in _event_params(frames_a, "delegation.cli.output"))
    assert all("ALPHA_ONLY" not in f["payload"]["chunk"] for f in _event_params(frames_b, "delegation.cli.output"))

    # Closing profile A sweeps only profile A's delegation; profile B still completes normally.
    auth_a.sessions.pop("same-sid")
    assert wait_until(lambda: proc_a.id not in cli_delegation.tracker._by_process, timeout=2.0)
    assert _event_params(frames_a, "delegation.cli.completed") == []

    proc_b.output_buffer = '{"type":"result","status":"success","stats":{"total_tokens":77}}\n'
    proc_b.exited = True
    proc_b.exit_code = 0
    assert wait_until(lambda: len(_event_params(frames_b, "delegation.cli.completed")) == 1, timeout=2.0)
    assert _event_params(frames_b, "delegation.cli.completed")[0]["payload"]["agent"] == "gemini"
    assert _event_params(frames_b, "delegation.cli.completed")[0]["payload"]["result"]["total_tokens"] == 77
    assert wait_until(lambda: cli_delegation.tracker._watcher is None, timeout=2.0)


def test_sink_install_chains_existing_callbacks_and_preserves_tui_sidecar(
    isolated_delegation_env, monkeypatch
):
    """Canonical sink installation wraps rather than overwrites existing output/close/fg sinks and coexists with legacy tui_gateway."""
    processes = isolated_delegation_env
    pre_out, pre_close, pre_fg = [], [], []
    process_registry.on_output = lambda s, chunk: pre_out.append((s.id, chunk))
    process_registry.on_close = lambda s, pid: pre_close.append(pid)
    terminal_output_stream.set_foreground_output_sink(lambda cid, chunk: pre_fg.append((cid, chunk)))

    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"canon-chain": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-chain", session_key="agent:main:local:dm:chain"
    )
    agent = SimpleNamespace(_interrupt_requested=False)
    local_viewer_events.wire(turn, agent)

    # Also invoke legacy tui_gateway wiring afterward; neither side should clobber the other or double-feed.
    legacy_emitted: list[tuple] = []
    monkeypatch.setattr(tui_server, "_emit", lambda ev, sid, payload=None: legacy_emitted.append((ev, sid, payload)) or True)
    monkeypatch.setattr(tui_server, "_sessions", {"legacy-1": {"session_key": "legacy-sk"}})
    monkeypatch.setattr(tui_server, "_sessions_lock", threading.RLock())
    tui_server._wire_desktop_sinks()
    # Re-wire canonical afterward to verify idempotent wrapping depth.
    local_desktop_ui._install_process_sinks()

    canon_proc = _FakeProcess(id="proc_c", session_key="agent:main:local:dm:chain")
    legacy_proc = _FakeProcess(id="proc_l", session_key="legacy-sk")
    processes[canon_proc.id] = canon_proc
    processes[legacy_proc.id] = legacy_proc

    # Track a canonical delegation and a legacy delegation to confirm no duplicate chunk ingestion.
    monkeypatch.setattr(cli_delegation.DelegationTracker, "_ensure_watcher", lambda self: None)
    turn.combined_tool_start_callback("call-c", "terminal", {"command": "codex exec 'x'", "background": True})
    turn.combined_tool_complete_callback("call-c", "terminal", {"command": "codex exec 'x'", "background": True}, {"session_id": "proc_c", "exit_code": 0})
    cli_delegation.tracker.handle_tool_start("legacy-1", "call-l", "terminal", {"command": "claude -p 'y'", "background": True})
    cli_delegation.tracker.handle_tool_complete("legacy-1", "call-l", "terminal", {"session_id": "proc_l", "exit_code": 0})

    process_registry.on_output(canon_proc, "C_LINE\n")
    process_registry.on_output(legacy_proc, "L_LINE\n")
    process_registry.on_close(canon_proc, "proc_c")
    process_registry.on_close(legacy_proc, "proc_l")
    terminal_output_stream.emit_foreground_output("fg-1", "FG_CHUNK")

    assert _event_params(frames, "agent.terminal.output")[0]["payload"] == {"process_id": "proc_c", "chunk": "C_LINE\n"}
    assert _event_params(frames, "terminal.close")[0]["payload"] == {"process_id": "proc_c"}
    assert ("agent.terminal.output", "legacy-1", {"process_id": "proc_l", "chunk": "L_LINE\n"}) in legacy_emitted
    assert ("terminal.close", "legacy-1", {"process_id": "proc_l"}) in legacy_emitted
    assert ("proc_c", "C_LINE\n") in pre_out
    assert "proc_c" in pre_close
    assert pre_fg == [("fg-1", "FG_CHUNK")]

    # Confirm exact single ingestion (no double-feeding) for both canonical and legacy entries.
    canon_key = cli_delegation.tracker._by_process["proc_c"]
    assert cli_delegation.tracker._entries[canon_key].pending == "C_LINE\n"
    assert cli_delegation.tracker._entries["call-l"].pending == "L_LINE\n"


def test_sink_install_reverse_order_legacy_first_then_canonical(
    isolated_delegation_env, monkeypatch
):
    """Installing legacy tui_gateway sinks before canonical gateway sinks preserves both without double-feeding."""
    processes = isolated_delegation_env
    legacy_emitted: list[tuple] = []
    monkeypatch.setattr(tui_server, "_emit", lambda ev, sid, payload=None: legacy_emitted.append((ev, sid, payload)) or True)
    monkeypatch.setattr(tui_server, "_sessions", {"legacy-2": {"session_key": "legacy-sk-2"}})
    monkeypatch.setattr(tui_server, "_sessions_lock", threading.RLock())
    tui_server._wire_desktop_sinks()

    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"canon-rev": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-rev", session_key="agent:main:local:dm:rev"
    )
    agent = SimpleNamespace(_interrupt_requested=False)
    local_viewer_events.wire(turn, agent)

    canon_proc = _FakeProcess(id="proc_rc", session_key="agent:main:local:dm:rev")
    legacy_proc = _FakeProcess(id="proc_rl", session_key="legacy-sk-2")
    processes[canon_proc.id] = canon_proc
    processes[legacy_proc.id] = legacy_proc

    monkeypatch.setattr(cli_delegation.DelegationTracker, "_ensure_watcher", lambda self: None)
    turn.combined_tool_start_callback("call-rc", "terminal", {"command": "codex exec 'x'", "background": True})
    turn.combined_tool_complete_callback("call-rc", "terminal", {"command": "codex exec 'x'", "background": True}, {"session_id": "proc_rc", "exit_code": 0})
    cli_delegation.tracker.handle_tool_start("legacy-2", "call-rl", "terminal", {"command": "claude -p 'y'", "background": True})
    cli_delegation.tracker.handle_tool_complete("legacy-2", "call-rl", "terminal", {"session_id": "proc_rl", "exit_code": 0})

    process_registry.on_output(canon_proc, "RC_LINE\n")
    process_registry.on_output(legacy_proc, "RL_LINE\n")
    process_registry.on_close(canon_proc, "proc_rc")
    process_registry.on_close(legacy_proc, "proc_rl")

    assert _event_params(frames, "agent.terminal.output")[0]["payload"] == {"process_id": "proc_rc", "chunk": "RC_LINE\n"}
    assert _event_params(frames, "terminal.close")[0]["payload"] == {"process_id": "proc_rc"}
    assert ("agent.terminal.output", "legacy-2", {"process_id": "proc_rl", "chunk": "RL_LINE\n"}) in legacy_emitted
    assert ("terminal.close", "legacy-2", {"process_id": "proc_rl"}) in legacy_emitted
    canon_key = cli_delegation.tracker._by_process["proc_rc"]
    assert cli_delegation.tracker._entries[canon_key].pending == "RC_LINE\n"
    assert cli_delegation.tracker._entries["call-rl"].pending == "RL_LINE\n"


def test_messaging_turn_never_emits_cli_delegation_events(isolated_delegation_env):
    """Messaging platform turns (e.g. Telegram) must not track or emit delegation.cli.* events."""
    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"tg-1": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority,
        session_id="tg-1",
        session_key="agent:main:telegram:dm:1",
        platform=Platform.TELEGRAM,
    )
    args = {"command": "codex exec --json 'task'", "background": True}
    turn.combined_tool_start_callback("call-tg", "terminal", args)
    turn.combined_tool_complete_callback("call-tg", "terminal", args, {"session_id": "proc_tg", "exit_code": 0})

    assert frames == []
    assert cli_delegation.tracker._entries == {}


def test_foreground_sink_wire_then_tool_start_delivers_chunk_once(
    isolated_delegation_env, monkeypatch
):
    """P1-1: repeated foreground sink installs (wire + tool_start + tui_gateway) must deliver each chunk once."""
    monkeypatch.setattr(cli_delegation.DelegationTracker, "_ensure_watcher", lambda self: None)
    stream = SessionEvents()
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"canon-once": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-once", session_key="agent:main:local:dm:once"
    )
    agent = SimpleNamespace(_interrupt_requested=False)

    # First turn path: wire installs sinks, then combined_tool_start_callback invokes _install_process_sinks again.
    local_viewer_events.wire(turn, agent)
    args = {"command": "claude -p 'Check once'"}
    turn.combined_tool_start_callback("call-fg-once", "terminal", args)
    local_desktop_ui._install_foreground_output_sink()
    monkeypatch.setattr(tui_server, "_emit", lambda *_a, **_k: True)
    monkeypatch.setattr(tui_server, "_sessions", {})
    monkeypatch.setattr(tui_server, "_sessions_lock", threading.RLock())
    tui_server._wire_desktop_sinks()

    terminal_output_stream.emit_foreground_output("call-fg-once", "HELLO\n")
    keys = cli_delegation.tracker._foreground_by_call_id["call-fg-once"]
    assert len(keys) == 1
    assert cli_delegation.tracker._entries[keys[0]].pending == "HELLO\n"

    # Also verify pre-existing raw bound method target does not get double-wrapped.
    terminal_output_stream.set_foreground_output_sink(cli_delegation.tracker.on_foreground_chunk)
    local_desktop_ui._install_foreground_output_sink()
    terminal_output_stream.emit_foreground_output("call-fg-once", "WORLD\n")
    assert cli_delegation.tracker._entries[keys[0]].pending == "HELLO\nWORLD\n"


def test_foreground_chunk_legacy_and_canonical_collision_and_background_shadowing(
    isolated_delegation_env, monkeypatch
):
    """P1-2: shared tool_call_id across legacy/canonical fails closed on fg/fg and never shadows canonical fg with legacy bg."""
    monkeypatch.setattr(cli_delegation.DelegationTracker, "_ensure_watcher", lambda self: None)
    legacy_emitted: list[tuple] = []
    cli_delegation.tracker.configure(
        emit=lambda ev, sid, payload: legacy_emitted.append((ev, sid, payload)),
        is_alive=lambda _sid: True,
    )

    stream = SessionEvents()
    authority = SimpleNamespace(
        profile_id="/profiles/default",
        sessions={"canon-col": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-col", session_key="agent:main:local:dm:col"
    )

    # Case 1: Legacy foreground + Canonical foreground sharing exact tool_call_id -> fail closed (no cross-leak).
    cli_delegation.tracker.handle_tool_start("legacy-fg", "call-dup", "terminal", {"command": "claude -p 'L'"})
    turn.combined_tool_start_callback("call-dup", "terminal", {"command": "codex exec 'C'"})
    cli_delegation.tracker.on_foreground_chunk("call-dup", "LEAK_TEST\n")

    assert cli_delegation.tracker._entries["call-dup"].pending == ""
    canon_dup_keys = [k for k in cli_delegation.tracker._foreground_by_call_id["call-dup"] if k != "call-dup"]
    assert len(canon_dup_keys) == 1
    assert cli_delegation.tracker._entries[canon_dup_keys[0]].pending == ""

    # Case 2: Legacy BACKGROUND + Canonical FOREGROUND sharing exact tool_call_id -> canonical fg receives chunk.
    cli_delegation.tracker.handle_tool_start(
        "legacy-bg", "call-mix", "terminal", {"command": "claude -p 'Lbg'", "background": True}
    )
    turn.combined_tool_start_callback("call-mix", "terminal", {"command": "codex exec 'Cfg'"})
    cli_delegation.tracker.on_foreground_chunk("call-mix", "CANON_FG_ONLY\n")

    assert cli_delegation.tracker._entries["call-mix"].pending == ""
    mix_keys = cli_delegation.tracker._foreground_by_call_id["call-mix"]
    assert len(mix_keys) == 1
    assert cli_delegation.tracker._entries[mix_keys[0]].pending == "CANON_FG_ONLY\n"


def test_retiring_and_retired_authority_sweeps_delegation_and_blocks_new_starts(
    isolated_delegation_env, monkeypatch
):
    """P1-3: retiring/retired profile authorities stop tracking and drop references even while sessions dict stays populated."""
    monkeypatch.setattr(cli_delegation, "FLUSH_INTERVAL_S", 0.02)
    processes = isolated_delegation_env

    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/retire-me",
        sessions={"canon-ret": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
        retiring=False,
        retired=False,
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-ret", session_key="agent:ret:local:dm:1"
    )
    args = {"command": "codex exec --json 'long task'", "background": True}
    turn.combined_tool_start_callback("call-ret-1", "terminal", args)
    proc = _FakeProcess(id="proc_ret_1", session_key="agent:ret:local:dm:1")
    processes[proc.id] = proc
    turn.combined_tool_complete_callback("call-ret-1", "terminal", args, {"session_id": proc.id, "exit_code": 0})
    assert proc.id in cli_delegation.tracker._by_process

    # _retire_profile_authority flips retiring=True without clearing authority.sessions.
    authority.retiring = True
    assert wait_until(lambda: proc.id not in cli_delegation.tracker._by_process, timeout=2.0)
    assert wait_until(lambda: cli_delegation.tracker._watcher is None, timeout=2.0)
    assert _event_params(frames, "delegation.cli.completed") == []

    # Retired authority refuses new delegation tracking even when session_id remains in sessions.
    authority.retiring = False
    authority.retired = True
    before_started = len(_event_params(frames, "delegation.cli.started"))
    turn.combined_tool_start_callback("call-ret-2", "terminal", args)
    assert len(_event_params(frames, "delegation.cli.started")) == before_started
    assert cli_delegation.tracker._entries == {}


def test_concurrent_sink_install_wraps_each_layer_once(isolated_delegation_env, monkeypatch):
    """P2-4: concurrent _install_process_sinks calls serialize under _lock without duplicate wrapping."""
    monkeypatch.setattr(cli_delegation.DelegationTracker, "_ensure_watcher", lambda self: None)
    pre_out, pre_fg = [], []
    process_registry.on_output = lambda s, chunk: pre_out.append((s.id, chunk))
    terminal_output_stream.set_foreground_output_sink(lambda cid, chunk: pre_fg.append((cid, chunk)))

    barrier = threading.Barrier(6)

    def _install():
        barrier.wait()
        local_desktop_ui._install_process_sinks()

    threads = [threading.Thread(target=_install) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)

    cli_delegation.tracker.handle_tool_start("s1", "fg-race", "terminal", {"command": "claude -p 'x'"})
    terminal_output_stream.emit_foreground_output("fg-race", "ONCE\n")
    assert pre_fg == [("fg-race", "ONCE\n")]
    assert cli_delegation.tracker._entries["fg-race"].pending == "ONCE\n"

    proc = _FakeProcess(id="proc_race", session_key="unknown-sk")
    process_registry.on_output(proc, "OUT\n")
    assert pre_out == [("proc_race", "OUT\n")]


def test_run_turn_progress_emits_delegations_for_windows_suffixed_clis(isolated_delegation_env):
    """[CN-fork] P-213 (A10): TurnRunner progress callbacks emit delegation events for Windows .cmd/.exe CLIs."""
    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/win-cli",
        sessions={"canon-win": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-win", session_key="agent:win:local:dm:1"
    )

    samples = [
        ("call-win-codex", "codex.cmd exec --json 'test codex'", "codex", "exec", "test codex"),
        ("call-win-claude", "CLAUDE.EXE -p 'test claude'", "claude-code", "print", "test claude"),
        ("call-win-dsh", "dsh.exe headless --json 'test dsh'", "dsh", "headless", "test dsh"),
        ("call-win-gemini", "gemini.cmd -p 'test gemini'", "gemini", "print", "test gemini"),
    ]
    for call_id, command, expected_agent, expected_mode, expected_prompt in samples:
        args = {"command": command}
        turn.combined_tool_start_callback(call_id, "terminal", args)
        turn.combined_tool_complete_callback(call_id, "terminal", args, {"output": "ok\n", "exit_code": 0})

    # Maintenance subcommand with .cmd suffix must still be excluded.
    login_args = {"command": "codex.cmd login"}
    turn.combined_tool_start_callback("call-win-login", "terminal", login_args)
    turn.combined_tool_complete_callback("call-win-login", "terminal", login_args, {"output": "ok\n", "exit_code": 0})

    started = _event_params(frames, "delegation.cli.started")
    completed = _event_params(frames, "delegation.cli.completed")
    assert [
        (ev["payload"]["delegation_id"], ev["payload"]["agent"], ev["payload"]["mode"], ev["payload"]["prompt_excerpt"])
        for ev in started
    ] == [
        (call_id, expected_agent, expected_mode, expected_prompt)
        for call_id, _cmd, expected_agent, expected_mode, expected_prompt in samples
    ]
    assert [ev["payload"]["delegation_id"] for ev in completed] == [call_id for call_id, *_ in samples]
    assert all(ev["payload"]["status"] == "completed" for ev in completed)
    for ev in started:
        EVENTS["delegation.cli.started"].payload.model_validate(ev["payload"])
    for ev in completed:
        EVENTS["delegation.cli.completed"].payload.model_validate(ev["payload"])


def test_run_turn_progress_emits_delegations_for_unquoted_windows_paths(isolated_delegation_env):
    """[CN-fork] P-213 R2 (P1-4): TurnRunner callbacks emit delegations for unquoted Windows X:\\ and UNC paths."""
    stream = SessionEvents()
    frames = _attach_observer(stream)
    authority = SimpleNamespace(
        profile_id="/profiles/win-unquoted",
        sessions={"canon-win-path": SimpleNamespace(event_stream=stream, tool_progress_mode=None)},
    )
    turn, _ = _make_turn(
        authority=authority, session_id="canon-win-path", session_key="agent:winp:local:dm:1"
    )

    samples = [
        ("call-uwin-codex", r"C:\Users\foo\codex.cmd exec test", "codex", "exec", "test"),
        ("call-uwin-claude", r"C:\Users\foo\claude.exe -p test", "claude-code", "print", "test"),
        ("call-uwin-dsh", r"\\server\share\tools\dsh.exe headless test", "dsh", "headless", "test"),
        ("call-uwin-gemini", r"C:\Users\foo\gemini.cmd -p test", "gemini", "print", "test"),
    ]
    for call_id, command, expected_agent, expected_mode, expected_prompt in samples:
        args = {"command": command}
        turn.combined_tool_start_callback(call_id, "terminal", args)
        turn.combined_tool_complete_callback(call_id, "terminal", args, {"output": "ok\n", "exit_code": 0})

    login_args = {"command": r"C:\Users\foo\codex.cmd login"}
    turn.combined_tool_start_callback("call-uwin-login", "terminal", login_args)
    turn.combined_tool_complete_callback("call-uwin-login", "terminal", login_args, {"output": "ok\n", "exit_code": 0})

    started = _event_params(frames, "delegation.cli.started")
    completed = _event_params(frames, "delegation.cli.completed")
    assert [
        (ev["payload"]["delegation_id"], ev["payload"]["agent"], ev["payload"]["mode"], ev["payload"]["prompt_excerpt"])
        for ev in started
    ] == [
        (call_id, expected_agent, expected_mode, expected_prompt)
        for call_id, _cmd, expected_agent, expected_mode, expected_prompt in samples
    ]
    assert [ev["payload"]["delegation_id"] for ev in completed] == [call_id for call_id, *_ in samples]
