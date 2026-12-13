"""[CN-fork] P-114: the darwin deleted-WAL holder scan only walks interpreter / Hermes processes and
only looks up vnode descriptors.

Upstream walked every descriptor of every process on each state.db open (7-19s on a busy Mac).
v1.0 moved the walk to ``darwinfds`` and made it one shared walk with a back-off after an overrun,
which replaces the cn.3 stop-on-timeout half of this patch; the narrowing below is what the fork
still adds. libproc is faked, so these run on every platform.
"""

from __future__ import annotations

import ctypes
import struct

from persistence.sqlite._state import darwinfds


class _Libproc:
    """Every pid lists one vnode fd; records which pids and fds were looked up."""

    def __init__(self, fdtypes=(darwinfds._DARWIN_FDTYPE_VNODE,)):
        self.fdtypes = fdtypes
        self.listed: list[int] = []
        self.looked: list[tuple[int, int]] = []

    def proc_pidinfo(self, pid, flavor, arg, buf, size):
        self.listed.append(pid)
        payload = b"".join(struct.pack("<iI", 3 + i, t) for i, t in enumerate(self.fdtypes))
        ctypes.memmove(buf, payload, len(payload))
        return len(payload)

    def proc_pidfdinfo(self, pid, fd, flavor, record, size):
        self.looked.append((pid, fd))
        return 0


def test_walk_visits_only_candidate_pids(monkeypatch):
    lib = _Libproc()
    monkeypatch.setattr(darwinfds, "_darwin_libproc", lambda: lib)
    monkeypatch.setattr(darwinfds, "_darwin_all_pids", lambda _lib: list(range(1, 1000)))
    monkeypatch.setattr(darwinfds, "_darwin_candidate_pids", lambda _lib: [7, 9])
    assert list(darwinfds.iter_darwin_fd_targets()) == []
    assert lib.listed == [7, 9]


def test_walk_falls_back_to_every_same_user_pid_without_names(monkeypatch):
    lib = _Libproc()
    monkeypatch.setattr(darwinfds, "_darwin_libproc", lambda: lib)
    monkeypatch.setattr(darwinfds, "_darwin_all_pids", lambda _lib: [1, 2, 3])
    monkeypatch.setattr(darwinfds, "_darwin_candidate_pids", lambda _lib: None)
    assert list(darwinfds.iter_darwin_fd_targets()) == []
    assert lib.listed == [1, 2, 3]


def test_candidate_pids_keep_only_interpreters_and_hermes(monkeypatch):
    names = {1: b"launchd", 2: b"python3.15", 3: b"Python", 4: b"hermes", 5: b"hermes-agent-cn-runtime",
             6: b"prl_vm_app", 7: b"node"}

    class _Lib:
        def proc_name(self, pid, buf, size):
            raw = names[pid]
            ctypes.memmove(buf, raw + b"\x00", len(raw) + 1)
            return len(raw)

    monkeypatch.setattr(darwinfds, "_darwin_all_pids", lambda _lib: sorted(names))
    assert darwinfds._darwin_candidate_pids(_Lib()) == [2, 3, 4, 5]


def test_candidate_pids_unavailable_without_proc_name():
    assert darwinfds._darwin_candidate_pids(object()) is None


def test_non_vnode_descriptors_are_not_looked_up(monkeypatch):
    lib = _Libproc(fdtypes=(2, 6))  # socket, pipe
    monkeypatch.setattr(darwinfds, "_darwin_libproc", lambda: lib)
    monkeypatch.setattr(darwinfds, "_darwin_candidate_pids", lambda _lib: [42])
    assert list(darwinfds.iter_darwin_fd_targets()) == []
    assert lib.listed == [42] and lib.looked == []
