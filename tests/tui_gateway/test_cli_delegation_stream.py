"""P-047: DelegationTracker 后台输出流与终态检测。

不起 watcher 线程，同步调用 ``on_chunk`` / ``_tick_entry`` / ``_sweep``，
验证：跨 chunk 半行 JSONL 拼接、单次冲刷 chunk 上限、累计 256KB 截断、
ANSI 剥离、进程退出状态映射（completed/failed/killed/lost）、进程消失
判 lost、死会话静默清理。
"""
from __future__ import annotations


import json
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from tui_gateway import cli_delegation
from tui_gateway.cli_delegation import DelegationTracker


@dataclass
class FakeProcessSession:
    id: str
    exited: bool = False
    exit_code: int | None = None
    completion_reason: str = "exited"
    output_buffer: str = ""
    session_key: str = "sk"
    pid: int = 4242
    process: object = None
    extra: dict = field(default_factory=dict)


@pytest.fixture
def rig(monkeypatch):
    """独立 tracker 实例 + 事件收集 + 假 process registry。"""
    processes: dict[str, FakeProcessSession] = {}
    collected: list[tuple[str, str, dict]] = []

    tracker = DelegationTracker()
    tracker.configure(
        emit=lambda event, sid, payload: collected.append((event, sid, payload)),
        is_alive=lambda sid: sid != "dead-sid",
    )
    tracker._ensure_watcher = lambda: None  # 测试内同步驱动，不起线程
    monkeypatch.setattr(
        DelegationTracker,
        "_lookup_process",
        staticmethod(lambda psid: processes.get(psid or "")),
    )
    return tracker, processes, collected


def _bind_background(tracker, processes, *, agent="claude", psid="proc_1", sid="sid-1", handle=None):
    command = (
        "claude -p 'Summarize repo' --output-format stream-json --verbose"
        if agent == "claude"
        else "codex exec --json 'task'"
    )
    args = {"command": command, "background": True, "pty": agent != "claude"}
    process = FakeProcessSession(id=psid, process=handle)
    processes[psid] = process
    tracker.handle_tool_start(sid, f"deleg-{psid}", "terminal", args)
    tracker.handle_tool_complete(
        sid,
        f"deleg-{psid}",
        "terminal",
        {"output": "Background process started", "session_id": psid, "exit_code": 0},
    )
    return tracker._entries[f"deleg-{psid}"], process


def _events_of(collected, event_type):
    return [payload for event, _sid, payload in collected if event == event_type]


def test_half_line_jsonl_is_assembled_across_chunks(rig):
    tracker, processes, collected = rig
    entry, process = _bind_background(tracker, processes)

    line = json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "hello world"}]},
    })
    tracker.on_chunk(process, line[:20])
    tracker._tick_entry(entry)
    outputs = _events_of(collected, "delegation.cli.output")
    # 半行留在 remainder：chunk 照发，events 为空。
    assert len(outputs) == 1
    assert outputs[0]["events"] == []
    assert outputs[0]["chunk"] == line[:20]

    tracker.on_chunk(process, line[20:] + "\n")
    tracker._tick_entry(entry)
    outputs = _events_of(collected, "delegation.cli.output")
    assert len(outputs) == 2
    assert outputs[1]["events"] == [{"kind": "text", "text": "hello world"}]


def test_foreground_chunks_stream_before_tool_complete(rig):
    tracker, _processes, collected = rig
    tracker.handle_tool_start(
        "sid-live",
        "deleg-live",
        "terminal",
        {"command": "codex exec --json 'task'", "pty": True},
    )
    entry = tracker._entries["deleg-live"]

    tracker.on_foreground_chunk(
        "deleg-live",
        '{"type":"thread.started","thread_id":"thread-1","cwd":"/repo"}\n',
    )
    tracker.on_foreground_chunk("deleg-live", "Reconnecting... 1/5\n")
    tracker._flush_entry(entry)

    outputs = _events_of(collected, "delegation.cli.output")
    assert len(outputs) == 1
    assert outputs[0]["events"] == [
        {
            "kind": "init",
            "session_id": "thread-1",
            "workdir": "/repo",
        },
        {"kind": "raw", "text": "Reconnecting... 1/5"},
    ]
    assert _events_of(collected, "delegation.cli.completed") == []

    tracker.handle_tool_complete(
        "sid-live",
        "deleg-live",
        "terminal",
        {
            "output": (
                '{"type":"thread.started","thread_id":"thread-1",'
                '"cwd":"/repo"}\n'
                '{"type":"turn.completed","usage":'
                '{"input_tokens":10,"output_tokens":5}}'
            ),
            "exit_code": 0,
        },
    )
    completed = _events_of(collected, "delegation.cli.completed")[-1]
    assert completed["status"] == "completed"
    assert completed["result"] == {
        "session_id": "thread-1",
        "workdir": "/repo",
        "input_tokens": 10,
        "output_tokens": 5,
    }


def test_chunk_is_capped_and_stream_total_cap_degrades_to_events_only(rig):
    tracker, processes, collected = rig
    entry, process = _bind_background(tracker, processes)

    tracker.on_chunk(process, "x" * 10_000 + "\n")
    tracker._tick_entry(entry)
    outputs = _events_of(collected, "delegation.cli.output")
    assert len(outputs[0]["chunk"]) <= cli_delegation.CHUNK_CAP

    # 灌满累计上限后：chunk 停发、truncated 标记，事件仍解析。
    entry.streamed = cli_delegation.STREAM_TOTAL_CAP + 1
    entry.stream_capped = True
    result_line = json.dumps({
        "type": "result", "subtype": "success", "session_id": "s", "num_turns": 1,
    })
    tracker.on_chunk(process, result_line + "\n")
    tracker._tick_entry(entry)
    outputs = _events_of(collected, "delegation.cli.output")
    last = outputs[-1]
    assert last["chunk"] == ""
    assert last["truncated"] is True
    assert last["events"][0]["kind"] == "result"


def test_ansi_is_stripped_at_ingestion(rig):
    tracker, processes, collected = rig
    entry, process = _bind_background(tracker, processes, agent="codex", psid="proc_2")

    tracker.on_chunk(process, "\x1b[31mred text\x1b[0m\n")
    tracker._tick_entry(entry)
    outputs = _events_of(collected, "delegation.cli.output")
    assert "\x1b" not in outputs[0]["chunk"]
    assert "red text" in outputs[0]["chunk"]


def test_foreground_cwd_wrapper_marker_is_not_rendered_as_progress(rig):
    tracker, _processes, collected = rig
    tracker.handle_tool_start(
        "sid-marker",
        "deleg-marker",
        "terminal",
        {"command": "codex exec --json 'task'"},
    )
    entry = tracker._entries["deleg-marker"]
    tracker.on_foreground_chunk(
        "deleg-marker",
        "__HERMES_CWD_session__/repo__HERMES_CWD_session__\n",
    )
    tracker._flush_entry(entry)

    assert _events_of(collected, "delegation.cli.output") == []


def test_exit_status_mapping_and_result_extraction(rig):
    tracker, processes, collected = rig

    # exit 0 → completed，且从 output_buffer 提取 stream-json result。
    entry, process = _bind_background(tracker, processes, psid="proc_ok")
    process.exited = True
    process.exit_code = 0
    process.output_buffer = "\n".join([
        '{"type":"system","subtype":"init","session_id":"cc-1","model":"opus"}',
        '{"type":"result","subtype":"success","session_id":"cc-1","num_turns":2,'
        '"total_cost_usd":0.01,"is_error":false}',
    ])
    tracker._tick_entry(entry)
    completed = _events_of(collected, "delegation.cli.completed")
    assert completed[-1]["status"] == "completed"
    assert completed[-1]["result"]["session_id"] == "cc-1"
    assert completed[-1]["execution"] == "background"

    # 非零退出 → failed。
    entry, process = _bind_background(tracker, processes, psid="proc_fail")
    process.exited = True
    process.exit_code = 2
    tracker._tick_entry(entry)
    assert _events_of(collected, "delegation.cli.completed")[-1]["status"] == "failed"

    # killed → killed。
    entry, process = _bind_background(tracker, processes, psid="proc_kill")
    process.exited = True
    process.exit_code = -9
    process.completion_reason = "killed"
    tracker._tick_entry(entry)
    assert _events_of(collected, "delegation.cli.completed")[-1]["status"] == "killed"

    # 进程从 registry 消失 → lost。
    entry, process = _bind_background(tracker, processes, psid="proc_gone")
    del processes["proc_gone"]
    tracker._tick_entry(entry)
    assert _events_of(collected, "delegation.cli.completed")[-1]["status"] == "lost"

    # 全部终态后无残留。
    assert tracker._entries == {}
    assert tracker._by_process == {}


def test_dead_session_is_swept_silently(rig):
    tracker, processes, collected = rig
    entry, _process = _bind_background(tracker, processes, psid="proc_dead", sid="dead-sid")
    before = len(_events_of(collected, "delegation.cli.completed"))
    tracker._sweep()
    after = len(_events_of(collected, "delegation.cli.completed"))
    assert before == after  # 静默清理，不发终态
    assert entry.delegation_id not in tracker._entries
    assert tracker._by_process == {}


@pytest.mark.parametrize("handle", [None, SimpleNamespace(poll=lambda: None)])
def test_running_process_renews_at_six_hours_and_keeps_total_duration(rig, monkeypatch, handle):
    tracker, processes, collected = rig
    entry, proc = _bind_background(tracker, processes, handle=handle)
    started = entry.created_at
    for elapsed in (21600, 21601, 43202, 86403):
        monkeypatch.setattr(cli_delegation.time, "time", lambda: started + elapsed)
        tracker._sweep()
        assert tracker._entries[entry.entry_key] is entry
        assert tracker._by_process[proc.id] == entry.entry_key
        assert not _events_of(collected, "delegation.cli.completed")
    proc.exited, proc.exit_code = True, 0
    tracker._tick_entry(entry)
    (completion,) = _events_of(collected, "delegation.cli.completed")
    assert completion["status"] == "completed"
    assert completion["duration_s"] == elapsed
    assert tracker._entries == tracker._by_process == {}


@pytest.mark.parametrize("state", ["gone", "reused", "closed", "exited", "handle_stopped", "handle_replaced"])
def test_expiry_requires_the_same_live_registration_and_session(rig, monkeypatch, state):
    tracker, processes, collected = rig
    handle = SimpleNamespace(poll=lambda: None)
    entry, proc = _bind_background(tracker, processes, handle=handle)
    monkeypatch.setattr(cli_delegation.time, "time", lambda: entry.created_at + 21600)

    def replace_registration():
        processes[proc.id] = FakeProcessSession(id=proc.id)
        tracker.on_chunk(processes[proc.id], "other owner's output")

    def finish_process():
        proc.exited, proc.exit_code = True, 0

    actions = {
        "gone": lambda: processes.pop(proc.id),
        "reused": replace_registration,
        "closed": lambda: tracker.configure(tracker._emit, is_alive=lambda sid: False),
        "exited": finish_process,
        "handle_stopped": lambda: setattr(handle, "poll", lambda: 7),
        "handle_replaced": lambda: setattr(proc, "process", SimpleNamespace(poll=lambda: None)),
    }
    actions[state]()
    tracker._sweep()
    tracker._sweep()
    assert tracker._entries == tracker._by_process == {}
    assert not _events_of(collected, "delegation.cli.output")
    completed = _events_of(collected, "delegation.cli.completed")
    expected = {"closed": [], "exited": ["completed"]}.get(state, ["lost"])
    assert [item["status"] for item in completed] == expected


def test_unterminated_output_stays_bounded_across_flushes_and_next_json_line_survives(rig):
    tracker, processes, collected = rig
    entry, proc = _bind_background(tracker, processes)
    for _ in range(12):
        tracker.on_chunk(proc, "界" * cli_delegation.PENDING_BUFFER_CAP)
        assert len(entry.pending) <= cli_delegation.PENDING_BUFFER_CAP
        tracker._tick_entry(entry)
        assert len(entry.remainder) <= cli_delegation.PENDING_BUFFER_CAP
    tracker.on_chunk(proc, '\n{"type":"result","subtype":"success","session_id":"still-here"}\n')
    tracker._tick_entry(entry)
    last = _events_of(collected, "delegation.cli.output")[-1]
    assert last["truncated"] and last["chunk"] == ""
    assert last["events"][-1]["session_id"] == "still-here"


def test_background_early_output_watermark_deduplicates_late_on_chunk(rig):
    """P2-2: real ProcessSession early output buffered before bind is neither duplicated nor lost."""
    from terminal_backends.process_registry import ProcessSession

    tracker, processes, _collected = rig
    proc = ProcessSession(id="proc_wm", command="codex exec --json 'x'")
    proc.append_output("EARLY_LINE\n")
    processes[proc.id] = proc

    args = {"command": "codex exec --json 'x'", "background": True}
    tracker.handle_tool_start("sid-wm", "deleg-wm", "terminal", args)
    tracker.handle_tool_complete(
        "sid-wm", "deleg-wm", "terminal", {"session_id": proc.id, "exit_code": 0}
    )

    # Late reader on_chunk for the already-buffered chunk must be deduplicated by offset watermark.
    tracker.on_chunk(proc, "EARLY_LINE\n")
    assert tracker._entries["deleg-wm"].pending == "EARLY_LINE\n"

    # Subsequent chunks append strictly once.
    proc.append_output("NEXT_LINE\n")
    tracker.on_chunk(proc, "NEXT_LINE\n")
    assert tracker._entries["deleg-wm"].pending == "EARLY_LINE\nNEXT_LINE\n"


def test_ensure_watcher_starts_single_thread_and_checks_identity_on_exit(monkeypatch):
    """P2-1: concurrent _ensure_watcher spawns only one watcher; stale thread exit does not clear a newer watcher."""
    import threading
    from tests.waiting import wait_until

    monkeypatch.setattr(cli_delegation, "FLUSH_INTERVAL_S", 0.02)
    tracker = DelegationTracker()
    tracker.configure(emit=lambda *_a: None, is_alive=lambda _sid: True)
    tracker.handle_tool_start("sid-w", "call-w", "terminal", {"command": "claude -p 'x'"})

    created_threads: list[threading.Thread] = []
    real_thread = threading.Thread

    def _spy_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        created_threads.append(t)
        return t

    monkeypatch.setattr(cli_delegation.threading, "Thread", _spy_thread)
    barrier = threading.Barrier(4)

    def _worker():
        barrier.wait()
        tracker._ensure_watcher()

    callers = [real_thread(target=_worker) for _ in range(4)]
    for t in callers:
        t.start()
    for t in callers:
        t.join(timeout=2.0)

    assert len(created_threads) == 1
    assert tracker._watcher is created_threads[0]

    tracker.reset()
    assert wait_until(lambda: tracker._watcher is None, timeout=2.0)


def test_transferred_process_neither_renews_nor_leaks_output_to_previous_owner(rig, monkeypatch):
    tracker, processes, collected = rig
    entry, proc = _bind_background(tracker, processes)
    # ProcessRegistry.transfer_ownership mutates an existing registration in place.
    proc.owner_task_id = "new-owner"
    proc.session_key = "other-session"
    tracker.on_chunk(proc, "private to other-session\n")
    monkeypatch.setattr(cli_delegation.time, "time", lambda: entry.created_at + 21601)
    tracker._sweep()
    assert not _events_of(collected, "delegation.cli.output")
    assert [item["status"] for item in _events_of(collected, "delegation.cli.completed")] == ["lost"]


def test_single_oversized_record_cannot_be_parsed_as_a_fresh_event(rig):
    tracker, processes, collected = rig
    entry, proc = _bind_background(tracker, processes)
    suffix = '{"type":"result","subtype":"success","session_id":"spurious"}\n'
    tracker.on_chunk(proc, "ignored" + suffix.rjust(cli_delegation.PENDING_BUFFER_CAP))
    tracker._tick_entry(entry)
    assert not _events_of(collected, "delegation.cli.output")[-1]["events"]
