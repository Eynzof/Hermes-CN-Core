"""Cleanup invariants for ``windows_ssh_runtime`` private-file writes on failure.

Uses dependency injection of the ``_win32`` namespace (never mutating ``sys.platform``) with a
handle-tracking fake that enforces Windows close-before-unlink semantics. Real native Windows
handle/ACL behavior is covered in ``test_windows_ssh_runtime_windows.py``.
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import windows_ssh_runtime as wsr

_CREATE_NEW = 1
_OPEN_EXISTING = 3


class _FakeWin32Error(Exception):
    def __init__(self, winerror: int, message: str = "win32 error"):
        super().__init__(winerror, message)
        self.winerror = winerror


def _install_fake_win32(
    monkeypatch,
    *,
    get_file_info_exc: BaseException | None = None,
    write_file_exc: BaseException | None = None,
    move_file_exc: BaseException | None = None,
):
    """Install a handle-tracking fake pywin32 namespace that mirrors Windows CreateFile/CloseHandle."""
    open_handles: dict[int, Path] = {}
    closed_handles: list[int] = []
    next_handle = 100

    def _create_file(path_str, _access, _share, _sa, creation, _flags, _template):
        nonlocal next_handle
        path = Path(path_str)
        if creation == _CREATE_NEW:
            if path.exists():
                raise _FakeWin32Error(80, "ERROR_FILE_EXISTS")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
        elif creation == _OPEN_EXISTING:
            if not path.exists():
                raise _FakeWin32Error(2, "ERROR_FILE_NOT_FOUND")
        else:
            raise AssertionError(f"unexpected creation disposition: {creation}")
        handle = next_handle
        next_handle += 1
        open_handles[handle] = path
        return handle

    def _get_final_path(handle, _flags):
        return f"\\\\?\\{os.path.abspath(str(open_handles[handle]))}"

    def _get_file_info(handle):
        assert handle in open_handles
        if get_file_info_exc is not None:
            raise get_file_info_exc
        return (0x80,)  # FILE_ATTRIBUTE_NORMAL (not a reparse point)

    def _write_file(handle, data):
        assert handle in open_handles
        if write_file_exc is not None:
            raise write_file_exc
        open_handles[handle].write_bytes(data)
        return (0, len(data))

    def _flush(handle):
        assert handle in open_handles

    def _close_handle(handle):
        assert handle in open_handles, f"double close or unknown handle {handle}"
        open_handles.pop(handle)
        closed_handles.append(handle)

    def _move_file_ex(src, dst, _flags):
        if move_file_exc is not None:
            raise move_file_exc
        Path(src).replace(dst)

    # Enforce Windows close-before-unlink: unlinking a path with an open handle fails.
    real_unlink = Path.unlink

    def _guarded_unlink(self, *args, **kwargs):
        resolved = os.path.normcase(os.path.abspath(str(self)))
        for open_path in open_handles.values():
            if os.path.normcase(os.path.abspath(str(open_path))) == resolved:
                raise PermissionError(13, "sharing violation: handle still open", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _guarded_unlink)

    fake_win32 = SimpleNamespace(
        pywintypes=SimpleNamespace(error=_FakeWin32Error),
        win32con=SimpleNamespace(
            CREATE_NEW=_CREATE_NEW,
            OPEN_EXISTING=_OPEN_EXISTING,
            GENERIC_READ=0x80000000,
            GENERIC_WRITE=0x40000000,
            READ_CONTROL=0x00020000,
            DELETE=0x00010000,
            FILE_ATTRIBUTE_NORMAL=0x80,
            FILE_FLAG_BACKUP_SEMANTICS=0x02000000,
            FILE_SHARE_READ=1,
            FILE_SHARE_WRITE=2,
            FILE_SHARE_DELETE=4,
        ),
        win32file=SimpleNamespace(
            CreateFile=_create_file,
            GetFinalPathNameByHandle=_get_final_path,
            GetFileInformationByHandle=_get_file_info,
            WriteFile=_write_file,
            FlushFileBuffers=_flush,
            CloseHandle=_close_handle,
            MoveFileEx=_move_file_ex,
        ),
    )
    monkeypatch.setattr(wsr, "_win32", lambda: fake_win32)
    monkeypatch.setattr(wsr, "_security_attributes", lambda: None)
    monkeypatch.setattr(wsr, "_verify_security", lambda _handle: None)
    return open_handles, closed_handles


def test_write_private_file_cleans_up_zero_byte_file_when_get_file_information_fails(tmp_path, monkeypatch):
    """Exact cn.11 failure: CreateFile(CREATE_NEW) succeeds, then GetFileInformationByHandle
    raises ModuleNotFoundError('win32timezone') — handle must close and no 0-byte file may remain."""
    open_handles, closed_handles = _install_fake_win32(
        monkeypatch,
        get_file_info_exc=ModuleNotFoundError("No module named 'win32timezone'"),
    )
    target = tmp_path / "host-serve.token"

    with pytest.raises(ModuleNotFoundError, match="win32timezone"):
        wsr.write_private_file(target, b"live-session-token")

    assert not open_handles
    assert len(closed_handles) == 1
    assert not target.exists()


def test_write_private_file_cleans_up_zero_byte_file_when_write_file_fails(tmp_path, monkeypatch):
    """If WriteFile fails after _open succeeds, _write_new must close the handle and remove the file."""
    open_handles, closed_handles = _install_fake_win32(
        monkeypatch,
        write_file_exc=OSError("disk full"),
    )
    target = tmp_path / "host-serve.token"

    with pytest.raises(OSError, match="disk full"):
        wsr.write_private_file(target, b"live-session-token")

    assert not open_handles
    assert len(closed_handles) == 1
    assert not target.exists()


def test_open_existing_preserves_file_when_verification_fails(tmp_path, monkeypatch):
    """OPEN_EXISTING failures in _open must close the handle without deleting the existing file."""
    open_handles, closed_handles = _install_fake_win32(
        monkeypatch,
        get_file_info_exc=ModuleNotFoundError("No module named 'win32timezone'"),
    )
    target = tmp_path / "existing.token"
    target.write_bytes(b"keep-existing-content")

    with pytest.raises(ModuleNotFoundError, match="win32timezone"):
        wsr._open_existing(target, 0x80000000)

    assert not open_handles
    assert len(closed_handles) == 1
    assert target.exists()
    assert target.read_bytes() == b"keep-existing-content"


def test_write_new_and_upload_token_preserve_preexisting_file_on_create_new_collision(tmp_path, monkeypatch):
    """When CreateFile(CREATE_NEW) fails because the target already exists, neither _write_new nor
    upload_token may delete the pre-existing file."""
    open_handles, _closed = _install_fake_win32(monkeypatch)
    target = tmp_path / "already-there.token"
    target.write_bytes(b"original-secret")

    with pytest.raises(_FakeWin32Error):
        wsr._write_new(target, b"replacement")

    assert not open_handles
    assert target.read_bytes() == b"original-secret"

    ownership_id = "a" * 32
    spawn_nonce = "b" * 16
    token_dir = tmp_path / "desktop-ssh" / ownership_id
    token_dir.mkdir(parents=True)
    token_file = token_dir / f"{spawn_nonce}.token"
    token_file.write_bytes(b"c" * 64)
    monkeypatch.setattr(wsr, "_ensure_scope", lambda _oid: token_dir)
    monkeypatch.setattr(wsr, "_root", lambda: tmp_path / "desktop-ssh")

    with pytest.raises(_FakeWin32Error):
        wsr.upload_token(ownership_id, spawn_nonce, b"d" * 64)

    assert token_file.read_bytes() == b"c" * 64


def test_write_lock_cleans_up_temporary_file_when_move_fails(tmp_path, monkeypatch):
    """If MoveFileEx fails in write_lock, the staged temporary lock file must not linger."""
    open_handles, _closed = _install_fake_win32(
        monkeypatch,
        move_file_exc=OSError("access denied"),
    )
    ownership_id = "a" * 32
    lock_dir = tmp_path / "desktop-ssh" / ownership_id
    lock_dir.mkdir(parents=True)
    monkeypatch.setattr(wsr, "_ensure_scope", lambda _oid: lock_dir)
    monkeypatch.setattr(wsr, "_root", lambda: tmp_path / "desktop-ssh")

    with pytest.raises(OSError, match="access denied"):
        wsr.write_lock(ownership_id, {"spawnNonce": "1234567890abcdef"})

    assert not open_handles
    assert list(lock_dir.glob("*.lock.tmp")) == []
