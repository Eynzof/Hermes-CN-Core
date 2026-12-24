"""Filling the secret restore pipe never blocks the command's spawn, whatever room the pipe has.

The pipe is filled before the shell that reads it exists. macOS gives a new pipe only 512 bytes
once the system's pipe memory is tight, so "a small set fits the buffer" does not hold there: a
write with no reader yet blocked every foreground command for good.
"""

from __future__ import annotations

import os
import threading

import pytest

from terminal_backends import local_secret_handoff
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")

_WRITER = "hermes-secret-restore"


def _writers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == _WRITER]


@pytest.fixture
def full_pipe(monkeypatch):
    """``os.pipe`` hands out real pipes with no room left, so any write waits for the reader.
    Returns the number of filler bytes in front of the data."""
    real_pipe = os.pipe
    filled: list[int] = []

    def pipe() -> tuple[int, int]:
        read_fd, write_fd = real_pipe()
        os.set_blocking(write_fd, False)
        count = 0
        for size in (4096, 1):  # single bytes top up what a whole block no longer fits into
            try:
                while True:
                    count += os.write(write_fd, b"." * size)
            except BlockingIOError:
                pass
        os.set_blocking(write_fd, True)
        filled.append(count)
        return read_fd, write_fd

    monkeypatch.setattr(local_secret_handoff.os, "pipe", pipe)
    return filled


def _read_end(data: bytes) -> int:
    """``_pipe_with(data)`` on a thread, so a blocked call fails the test instead of hanging it."""
    result: list[int] = []
    caller = threading.Thread(target=lambda: result.append(local_secret_handoff._pipe_with(data)), daemon=True)
    caller.start()
    caller.join(timeout=5)
    assert result, "_pipe_with waits for a reader that only starts after it returns"
    return result[0]


@pytest.mark.parametrize("size", [0, 1, 513, 4096, 4097, 200_000])
def test_a_pipe_without_room_never_blocks_and_delivers_everything(full_pipe, size):
    data = (b"0123456789abcdef" * (size // 16 + 1))[:size]
    read_fd = _read_end(data)
    with os.fdopen(read_fd, "rb") as reader:
        received = reader.read()  # returns only at EOF, so the write end was closed too
    assert received[full_pipe[0]:] == data


def test_a_reader_that_closes_early_ends_the_writer(full_pipe):
    """A command that fails to spawn closes the read end unread; the writer must not stay behind."""
    os.close(_read_end(b"declare -x SERVICE_TOKEN=x\n"))
    wait_until(lambda: not _writers(), timeout=5, what="the writer thread ended")
