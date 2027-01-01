"""Concurrent execution of admitted read-only terminal batches through the executor."""

import json
import shutil
import subprocess
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.tool_dispatch_helpers import _plan_tool_batch_segments
from run_agent import AIAgent


def _tc(name="terminal", arguments="{}", call_id=None):
    return SimpleNamespace(
        id=call_id or f"call_{uuid.uuid4().hex[:8]}",
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


@pytest.fixture()
def agent():
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        a.client = MagicMock()
        return a


def test_planner_parallelizes_read_only_terminal_together_but_serializes_writes(tmp_path):
    calls = [
        _tc("terminal", '{"command":"git status"}', call_id="t1"),
        _tc("read_file", json.dumps({"path": str(tmp_path / "a.py")}), call_id="r1"),
        _tc("terminal", '{"command":"pytest tests/test_a.py -q"}', call_id="t2"),
    ]
    segments = _plan_tool_batch_segments(calls, execution_cwd=tmp_path)
    assert len(segments) == 1 and segments[0][0] == "parallel"
    assert [tc.id for tc in segments[0][1]] == ["t1", "r1", "t2"]

    mixed = [
        _tc("terminal", '{"command":"pytest tests/test_a.py -q"}', call_id="t1"),
        _tc("write_file", json.dumps({"path": str(tmp_path / "pkg" / "x.py"), "content": "x=1"}), call_id="w1"),
        _tc("terminal", '{"command":"git status"}', call_id="t2"),
    ]
    mixed_segments = _plan_tool_batch_segments(mixed, execution_cwd=tmp_path)
    for kind, seg_calls in mixed_segments:
        if kind == "parallel":
            names = {c.function.name for c in seg_calls}
            assert "terminal" not in names or "write_file" not in names
    # Non-admitted terminal (make build) stays a hard sequential barrier.
    barrier_batch = [
        _tc("terminal", '{"command":"make build"}', call_id="m1"),
        _tc("terminal", '{"command":"git status"}', call_id="t2"),
    ]
    bsegs = _plan_tool_batch_segments(barrier_batch, execution_cwd=tmp_path)
    assert all(kind == "sequential" for kind, _ in bsegs)


def test_config_kill_switch_restores_serial_terminal_barrier(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("terminal:\n  parallel_read_only: false\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = [
        _tc("terminal", '{"command":"git status"}', call_id="t1"),
        _tc("terminal", '{"command":"git diff"}', call_id="t2"),
    ]
    segments = _plan_tool_batch_segments(calls, execution_cwd=tmp_path)
    assert all(kind == "sequential" for kind, _ in segments)


def test_parallel_terminal_calls_overlap_and_preserve_result_order(agent):
    msg = SimpleNamespace(content="", tool_calls=[
        _tc("terminal", '{"command":"git status"}', call_id="t1"),
        _tc("terminal", '{"command":"git log -3 --oneline"}', call_id="t2"),
    ])
    messages = []
    rendezvous = threading.Barrier(2, timeout=15)
    events = []
    lock = threading.Lock()

    def fake_handle(name, args, task_id, **kwargs):
        assert name == "terminal"
        cid = kwargs["tool_call_id"]
        with lock:
            events.append(("start", cid))
        rendezvous.wait()  # raises BrokenBarrierError if the two calls run serially
        with lock:
            events.append(("end", cid))
        return json.dumps({"exit_code": 0, "error": None, "output": f"ran {args['command']}"})

    with patch("model_tools.handle_function_call", side_effect=fake_handle):
        agent._execute_tool_calls(msg, messages, "task-1")

    assert [m["tool_call_id"] for m in messages] == ["t1", "t2"]
    assert json.loads(messages[0]["content"])["output"] == "ran git status"
    assert json.loads(messages[1]["content"])["output"] == "ran git log -3 --oneline"


def test_real_parallel_terminal_commands_run_in_requested_workdir_without_cwd_race(agent, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([shutil.which("git") or "git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "tracked.txt").write_text("hello\n", encoding="utf-8")

    cmd1 = "git status --short"
    cmd2 = "git rev-parse --show-toplevel"
    msg = SimpleNamespace(content="", tool_calls=[
        _tc("terminal", json.dumps({"command": cmd1, "workdir": str(repo)}), call_id="t1"),
        _tc("terminal", json.dumps({"command": cmd2, "workdir": str(repo)}), call_id="t2"),
    ])
    messages = []
    agent._execute_tool_calls(msg, messages, "task-real")

    assert [m["tool_call_id"] for m in messages] == ["t1", "t2"]
    p0 = json.loads(messages[0]["content"])
    p1 = json.loads(messages[1]["content"])
    assert p0["exit_code"] == 0 and "tracked.txt" in p0["output"]
    assert p1["exit_code"] == 0 and "repo" in p1["output"].replace("\\", "/")
