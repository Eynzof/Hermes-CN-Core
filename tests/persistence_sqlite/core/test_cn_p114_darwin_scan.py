"""[CN-fork] P-114: the darwin deleted-WAL holder scan stays cheap and never leaks a busy thread.

Upstream walked every descriptor of every process on each state.db open (7-19s on a busy Mac,
so the 5s budget always expired and the abandoned thread kept spinning until process exit).
libproc is faked, so these run on every platform.
"""

from __future__ import annotations

import ctypes
import struct
import threading
import time

from persistence.sqlite._state import dbfile


class _ManyPidsLibproc:
    """Every pid has one vnode fd; each lookup is slow enough that the pass cannot finish."""

    def __init__(self):
        self.calls = 0

    def proc_pidinfo(self, pid, flavor, arg, buf, size):
        payload = struct.pack("<iI", 3, dbfile._DARWIN_FDTYPE_VNODE)
        ctypes.memmove(buf, payload, len(payload))
        return len(payload)

    def proc_pidfdinfo(self, pid, fd, flavor, record, size):
        self.calls += 1
        time.sleep(0.002)
        return 0


def test_timed_out_scan_thread_stops(monkeypatch):
    lib = _ManyPidsLibproc()
    monkeypatch.setattr(dbfile, "_darwin_libproc", lambda: lib)
    monkeypatch.setattr(dbfile, "_darwin_all_pids", lambda _lib: list(range(1, 200_000)))
    monkeypatch.setattr(dbfile, "_darwin_candidate_pids", lambda _lib: None)
    monkeypatch.setattr(dbfile, "_DARWIN_FD_SCAN_TIMEOUT_SECONDS", 0.2)
    before = {t.ident for t in threading.enumerate()}
    assert dbfile._iter_darwin_sidecar_holders("/nonexistent/state.db") == []
    leaked = [t for t in threading.enumerate() if t.ident not in before]
    deadline = time.monotonic() + 2.0
    for t in leaked:
        t.join(max(0.0, deadline - time.monotonic()))
    assert not any(t.is_alive() for t in leaked), "timed-out scan thread kept running"
    settled = lib.calls
    time.sleep(0.1)
    assert lib.calls == settled


def test_candidate_pids_keep_only_interpreters_and_hermes(monkeypatch):
    names = {1: b"launchd", 2: b"python3.15", 3: b"Python", 4: b"hermes", 5: b"hermes-agent-cn-runtime",
             6: b"prl_vm_app", 7: b"node"}

    class _Lib:
        def proc_name(self, pid, buf, size):
            raw = names[pid]
            ctypes.memmove(buf, raw + b"\x00", len(raw) + 1)
            return len(raw)

    monkeypatch.setattr(dbfile, "_darwin_all_pids", lambda _lib: sorted(names))
    assert dbfile._darwin_candidate_pids(_Lib()) == [2, 3, 4, 5]


def test_candidate_pids_unavailable_without_proc_name():
    assert dbfile._darwin_candidate_pids(object()) is None


def test_non_vnode_descriptors_are_not_looked_up(monkeypatch):
    class _Lib:
        looked = 0

        def proc_pidinfo(self, pid, flavor, arg, buf, size):
            payload = struct.pack("<iIiI", 3, 2, 4, 6)  # socket, pipe
            ctypes.memmove(buf, payload, len(payload))
            return len(payload)

        def proc_pidfdinfo(self, *a):
            _Lib.looked += 1
            return 0

    monkeypatch.setattr(dbfile, "_darwin_libproc", lambda: _Lib())
    assert list(dbfile._iter_darwin_fd_targets(pids=[42])) == []
    assert _Lib.looked == 0
