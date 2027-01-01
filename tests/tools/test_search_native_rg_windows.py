"""Native ripgrep on Windows must never look up a POSIX process group (#370)."""

import io
import os
import shlex
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import status
from tools.builtin.files import search
from tools.builtin.files.operations import Shell

pytestmark = pytest.mark.platforms("windows")


def _searcher(tmp_path):
    env = SimpleNamespace(uses_host_filesystem=True, is_local=True, cwd=str(tmp_path), env={})
    return search.Searcher(Shell(env))


@pytest.mark.parametrize("missing_pipe", [False, True])
def test_native_rg_stops_the_windows_tree_and_keeps_quoted_args(tmp_path, monkeypatch, missing_pipe):
    """Keep rg alive past the bound, including the early cleanup if stdout is unavailable."""
    assert not hasattr(os, "getpgid")
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1")
    proc = Mock(pid=123456, stdout=None if missing_pipe else io.BytesIO(b"one\ntwo\nthree\n"))
    proc.poll.return_value = None
    spawn = Mock(return_value=proc)
    terminate = Mock()
    monkeypatch.setattr(search.subprocess, "Popen", spawn)
    monkeypatch.setattr(status, "get_process_start_time", lambda pid: 42)
    monkeypatch.setattr(status, "terminate_pid", terminate)
    runner = _searcher(tmp_path)
    exe = r"C:\Program Files\rg.exe"
    root = r"E:\Bob's docs\项目"
    words = [runner.shell.quote_native(exe), "--files -g '*.txt' --", runner.shell.quote_native(root)]
    result = runner._run_rg_bounded(words, fetch_limit=2, timeout=5)

    assert spawn.call_args.args[0] == ["C:/Program Files/rg.exe", "--files", "-g", "*.txt", "--", "E:/Bob's docs/项目"]
    options = spawn.call_args.kwargs
    assert "start_new_session" not in options
    assert options["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    terminate.assert_called_once_with(proc.pid, force=True, expected_start_time=42)
    proc.wait.assert_called()
    if missing_pipe:
        assert result.exit_code == 2 and "stdout pipe unavailable" in result.stdout
    else:
        assert result.exit_code == 0 and result.stdout == "one\ntwo\n"
        assert proc.stdout.closed


@pytest.mark.parametrize("interrupted", [False, True])
def test_silent_native_rg_stops_on_windows(tmp_path, monkeypatch, interrupted):
    """Use a real Windows child that holds the pipe open until teardown."""
    monkeypatch.setattr(search.tool_interrupt, "is_interrupted", lambda: interrupted)
    child = [sys.executable, "-c", "import threading; threading.Event().wait(15)"]
    result = _searcher(tmp_path)._run_rg_native([shlex.join(child)], fetch_limit=2, timeout=0)
    assert result.exit_code == (130 if interrupted else 124)


def test_native_content_pattern_keeps_literal_backslashes(tmp_path, monkeypatch):
    runner = _searcher(tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1")
    proc = Mock(stdout=io.BytesIO(), stderr=io.BytesIO(), returncode=1, pid=123456)
    proc.poll.return_value = 1
    spawn = Mock(return_value=proc)
    monkeypatch.setattr(search.subprocess, "Popen", spawn)
    pattern = r"item\s+\d+"
    runner._search_with_rg(pattern, r"E:\foo\bar", None, 5, 0, "content", 0, rg_executable="rg")
    assert spawn.call_args.args[0][-4:] == ["-e", pattern, "--", "E:/foo/bar"]
    proc.kill.assert_not_called()
