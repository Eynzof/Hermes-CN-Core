"""Kernel reader threads must stop on anything that is not real bytes.

A bare ``MagicMock`` proc returns a truthy mock from ``read1()`` forever.
The readers used to treat that as data, spin, and grow without bound
(two pytest workers reached ~188 GB each). The fake pipe below gives up
after a fixed number of reads, so a regression fails fast here instead
of eating the machine.
"""

import threading
from unittest.mock import MagicMock

import pytest

from tools import code_kernel
from tools.code_kernel import SessionKernel, _stderr_reader, _stdout_reader

_READ_LIMIT = 1000


class _MockPipe:
    """read1() returns a fresh MagicMock, like an unconfigured mock proc."""

    def __init__(self, chunks=None):
        self.calls = 0
        self._chunks = list(chunks) if chunks is not None else None

    def read1(self, _n):
        self.calls += 1
        if self._chunks is not None:
            return self._chunks.pop(0)
        if self.calls > _READ_LIMIT:
            raise RuntimeError("reader kept reading a mock pipe")
        return MagicMock()


def _kernel(stdout=None, stderr=None) -> SessionKernel:
    kernel = SessionKernel(("owner", "strict", "python", "", frozenset()))
    kernel.sentinel = "@@TEST-SENTINEL@@"
    kernel.proc = MagicMock()
    kernel.proc.stdout = stdout or _MockPipe()
    kernel.proc.stderr = stderr or _MockPipe()
    return kernel


def _run(target, kernel, seconds=5.0):
    thread = threading.Thread(target=target, args=(kernel,), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"{target.__name__} did not stop"


def test_stderr_reader_stops_on_mock_stream():
    kernel = _kernel()
    _run(_stderr_reader, kernel)
    assert kernel.proc.stderr.calls == 1
    assert kernel.stderr_chunks == []


def test_stdout_reader_stops_on_mock_stream_and_reports_eof():
    kernel = _kernel()
    _run(_stdout_reader, kernel)
    assert kernel.proc.stdout.calls == 1
    assert kernel.raw_chunks == []
    assert kernel.response_q.get_nowait() == {"status": "kernel-eof"}


def test_stderr_reader_still_collects_real_bytes():
    kernel = _kernel(stderr=_MockPipe([b"warn: one\n", bytearray(b"two"), b""]))
    _run(_stderr_reader, kernel)
    assert b"".join(kernel.stderr_chunks) == b"warn: one\ntwo"


@pytest.mark.parametrize("chunk,done", [
    (b"", True),
    (None, True),
    (MagicMock(), True),
    ("text", True),
    (b"x", False),
    (bytearray(b"x"), False),
])
def test_stream_done(chunk, done):
    assert code_kernel._stream_done(chunk) is done
