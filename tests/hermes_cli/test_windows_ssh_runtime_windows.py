"""Native Windows cleanup invariants for ``windows_ssh_runtime`` (``platforms("windows")``).

Runs on real Windows against real NTFS handles and pywin32 ``CreateFile``/``CloseHandle`` so
close-before-unlink ordering and ``CREATE_NEW`` vs ``OPEN_EXISTING`` handling are proved on the
target OS without faking ``sys.platform``.
"""
from __future__ import annotations

import pytest

from hermes_cli import windows_ssh_runtime as wsr

pytestmark = pytest.mark.platforms("windows")


def test_write_private_file_removes_zero_byte_file_when_get_file_information_fails(tmp_path, monkeypatch):
    """Real CreateFile(CREATE_NEW) followed by GetFileInformationByHandle failure must close the
    handle and remove the 0-byte file instead of leaving it behind on NTFS."""
    import win32file

    target = tmp_path / "host-serve.token"
    monkeypatch.setattr(
        win32file,
        "GetFileInformationByHandle",
        lambda _handle: (_ for _ in ()).throw(ModuleNotFoundError("No module named 'win32timezone'")),
    )

    with pytest.raises(ModuleNotFoundError, match="win32timezone"):
        wsr.write_private_file(target, b"live-session-token")

    assert not target.exists()


def test_write_private_file_removes_zero_byte_file_when_write_file_fails(tmp_path, monkeypatch):
    """Real _open followed by WriteFile failure must close the handle and remove the 0-byte file."""
    import win32file

    target = tmp_path / "host-serve.token"
    monkeypatch.setattr(
        win32file,
        "WriteFile",
        lambda _handle, _data: (_ for _ in ()).throw(OSError("simulated write failure")),
    )

    with pytest.raises(OSError, match="simulated write failure"):
        wsr.write_private_file(target, b"live-session-token")

    assert not target.exists()


def test_open_existing_does_not_delete_file_when_get_file_information_fails(tmp_path, monkeypatch):
    """OPEN_EXISTING failures must never delete a pre-existing file."""
    import win32con
    import win32file

    target = tmp_path / "existing.token"
    wsr.write_private_file(target, b"keep-me")
    monkeypatch.setattr(
        win32file,
        "GetFileInformationByHandle",
        lambda _handle: (_ for _ in ()).throw(ModuleNotFoundError("No module named 'win32timezone'")),
    )

    with pytest.raises(ModuleNotFoundError, match="win32timezone"):
        wsr._open_existing(target, win32con.GENERIC_READ | win32con.READ_CONTROL)

    assert target.exists()
    assert target.read_bytes() == b"keep-me"


def test_write_new_does_not_delete_preexisting_file_when_create_new_fails(tmp_path):
    """CREATE_NEW collision (ERROR_FILE_EXISTS) must leave the existing file untouched."""
    import pywintypes

    target = tmp_path / "already-exists.token"
    wsr.write_private_file(target, b"original")

    with pytest.raises(pywintypes.error) as exc_info:
        wsr._write_new(target, b"replacement")

    assert exc_info.value.winerror == 80
    assert target.exists()
    assert target.read_bytes() == b"original"
