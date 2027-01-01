import runpy
import sys
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import psutil
import pytest

from scripts import smoke_runtime_no_respawn as smoke


BINARY = PureWindowsPath(r"C:\Program Files\Runtime\hermes.exe")


def test_windows_poll_uses_only_the_exact_executable(monkeypatch):
    def inaccessible(error):
        proc = Mock()
        type(proc).info = PropertyMock(side_effect=error)
        return proc

    processes = [
        inaccessible(psutil.NoSuchProcess(1)),
        inaccessible(psutil.AccessDenied(2)),
        SimpleNamespace(info={"pid": 3, "exe": None}),
        SimpleNamespace(info={"pid": 4, "exe": str(BINARY) + ".bak"}),
        SimpleNamespace(info={"pid": 5, "exe": r"C:\other\hermes.exe"}),
        SimpleNamespace(info={"pid": 6, "exe": "c:/PROGRAM FILES/runtime/./Hermes.EXE"},
                        cmdline=Mock(return_value=["run", "x" * 400])),
        SimpleNamespace(info={"pid": 7, "exe": str(BINARY)}, cmdline=Mock(side_effect=psutil.AccessDenied(7))),
        SimpleNamespace(info={"pid": 8, "exe": str(BINARY)}, cmdline=Mock(side_effect=psutil.NoSuchProcess(8))),
    ]
    iterator = Mock(return_value=iter(processes))
    monkeypatch.setattr(psutil, "process_iter", iterator)
    monkeypatch.setattr(smoke.subprocess, "run", Mock(side_effect=AssertionError("unexpected PowerShell")))

    assert smoke.running_windows(BINARY) == {6: "run " + "x" * 296, 7: str(BINARY), 8: str(BINARY)}
    iterator.assert_called_once_with(["pid", "exe"])

    iterator.side_effect = RuntimeError("enumeration failed")
    with pytest.raises(RuntimeError, match="enumeration failed"):
        smoke.running_windows(BINARY)


def test_windows_poll_falls_back_only_if_psutil_is_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    script = runpy.run_path(smoke.__file__)
    run = Mock(return_value=SimpleNamespace(stdout="11 runtime --help\r\n12 \r\n"))
    monkeypatch.setattr(smoke.subprocess, "run", run)

    assert script["running_windows"](BINARY) == {11: "runtime --help", 12: str(BINARY)}
    args, kwargs = run.call_args
    assert args[0][:3] == ["powershell", "-NoProfile", "-Command"]
    assert "$_.ExecutablePath -eq $env:SMOKE_BINARY" in args[0][3]
    assert kwargs["env"]["SMOKE_BINARY"] == str(BINARY)
    assert kwargs["check"]
