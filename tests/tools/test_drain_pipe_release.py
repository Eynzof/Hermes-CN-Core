"""Desktop #574: a foreground command that leaves a process holding stdout.

``adb devices`` starts a detached ``adb server`` that inherits the pipe.  On
Windows the drain thread then blocks in ``os.read`` forever, and closing the
fd blocks on the same CRT lock, so the terminal tool hung until the run-bound
timeout and Stop could not break it.
"""
import os
import subprocess
import sys
import threading
import time

import pytest

from tools.environments import base
from tools.environments.local import LocalEnvironment


def test_finished_thread_counts_as_released():
    t = threading.Thread(target=lambda: None)
    t.start()
    t.join()
    assert base._cancel_blocked_pipe_read(t) is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX has nothing to cancel")
def test_posix_never_cancels_a_live_thread():
    release = threading.Event()
    t = threading.Thread(target=release.wait, args=(5,), daemon=True)
    t.start()
    try:
        assert base._cancel_blocked_pipe_read(t) is False
    finally:
        release.set()
        t.join(5)


class _StuckStdout:
    """stdout whose iteration blocks like a pipe a leftover process holds."""

    def __init__(self):
        self.release = threading.Event()
        self.closed = False

    def fileno(self):
        return -1  # forces the iterable drain path on every platform

    def __iter__(self):
        self.release.wait(10)
        return iter(())

    def close(self):
        self.closed = True


class _ExitedProc:
    pid = 4242
    returncode = 0

    def __init__(self):
        self.stdout = _StuckStdout()

    def poll(self):
        return 0


def test_wait_skips_close_when_reader_cannot_be_released(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "_cancel_blocked_pipe_read", lambda thread: False)
    env = LocalEnvironment(cwd=str(tmp_path))
    proc = _ExitedProc()
    try:
        started = time.monotonic()
        result = env._wait_for_process(proc, timeout=30)
        assert time.monotonic() - started < 8
        assert result["returncode"] == 0
        assert proc.stdout.closed is False
    finally:
        proc.stdout.release.set()
        env.cleanup()


def test_wait_closes_stdout_once_reader_is_released(tmp_path, monkeypatch):
    def _release(thread):
        proc.stdout.release.set()
        thread.join(2)
        return not thread.is_alive()

    monkeypatch.setattr(base, "_cancel_blocked_pipe_read", _release)
    env = LocalEnvironment(cwd=str(tmp_path))
    proc = _ExitedProc()
    try:
        env._wait_for_process(proc, timeout=30)
        assert proc.stdout.closed is True
    finally:
        proc.stdout.release.set()
        env.cleanup()


@pytest.mark.skipif(os.name != "nt", reason="Windows CRT pipe-read behaviour")
def test_windows_cancel_unblocks_read_held_by_detached_grandchild():
    grandchild = "import time; time.sleep(30)"
    child = (
        "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r], "
        "creationflags=0x00000008, close_fds=False)" % grandchild
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    fd = proc.stdout.fileno()

    def _drain():
        try:
            while os.read(fd, 4096):
                pass
        except OSError:
            pass

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    proc.wait(10)
    t.join(1)
    assert t.is_alive(), "grandchild should still hold the pipe"

    started = time.monotonic()
    assert base._cancel_blocked_pipe_read(t) is True
    proc.stdout.close()
    assert time.monotonic() - started < 3
