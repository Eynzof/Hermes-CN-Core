"""[CN-fork] P-106: loop-tick witness socket survives a long HERMES_HOME.

The desktop app's home is
``~/Library/Application Support/cn.org.hermesagent.desktop/runtime/hermes-home``;
``state/gateway.loop-tick.<pid>.sock`` under it is ~121 bytes, over macOS's
104-byte sun_path, and the real log showed ``OSError: AF_UNIX path too long``.
"""

import asyncio
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest

from gateway import shutdown_watchdog as sw
from gateway.shutdown_watchdog import get_loop_tick_socket_path

DESKTOP_HOME = Path(
    "/Users/someone/Library/Application Support/cn.org.hermesagent.desktop/runtime/hermes-home"
)


def test_short_home_keeps_upstream_layout(tmp_path):
    home = Path("/h")
    assert get_loop_tick_socket_path(home, 42) == home / "state" / "gateway.loop-tick.42.sock"


def test_desktop_home_falls_back_to_short_temp_path():
    long_path = DESKTOP_HOME / "state" / "gateway.loop-tick.9999999.sock"
    assert len(str(long_path)) >= 104  # the real-world failure

    path = get_loop_tick_socket_path(DESKTOP_HOME, 9999999)
    assert len(os.fsencode(str(path))) < sw._AF_UNIX_PATH_MAX
    assert path.name.startswith("lt.") and path.name.endswith(".9999999.sock")
    # Producer and probe compute the same path; different homes / pids differ.
    assert path == get_loop_tick_socket_path(DESKTOP_HOME, 9999999)
    assert path != get_loop_tick_socket_path(DESKTOP_HOME, 9999998)
    assert path != get_loop_tick_socket_path(DESKTOP_HOME / "profiles" / "x", 9999999)


def test_sweep_glob_is_scoped_to_one_home():
    a = get_loop_tick_socket_path(DESKTOP_HOME, 1)
    b = get_loop_tick_socket_path(DESKTOP_HOME / "profiles" / "work", 1)
    glob_a = sw._loop_tick_sweep_glob(a)
    assert a.match(glob_a)
    assert not b.match(glob_a)
    assert sw._loop_tick_sweep_glob(Path("/h/state/gateway.loop-tick.1.sock")) == "gateway.loop-tick.*.sock"


def test_pid_is_second_last_component_for_stale_sweep():
    path = get_loop_tick_socket_path(DESKTOP_HOME, 4321)
    assert int(path.name.split(".")[-2]) == 4321


@pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX witness is POSIX-only")
def test_producer_binds_and_probe_answers_under_long_home(monkeypatch):
    from hermes_cli.gateway import _probe_loop_tick_socket

    root = Path(tempfile.mkdtemp(prefix="p106-"))
    home = root / ("Application Support" + "-x" * 40) / "cn.org.hermesagent.desktop" / "runtime" / "hermes-home"
    home.mkdir(parents=True)
    try:
        assert len(str(home / "state" / "gateway.loop-tick.1.sock")) >= 104
        monkeypatch.setattr(sw, "DEFAULT_HEARTBEAT_INTERVAL_S", 1.0)

        async def scenario():
            stop = asyncio.Event()
            task = asyncio.create_task(
                sw.loop_heartbeat_forever(interval_s=1.0, home=home, should_continue=lambda: not stop.is_set())
            )
            path = get_loop_tick_socket_path(home)
            for _ in range(100):
                if path.is_socket():
                    break
                await asyncio.sleep(0.02)
            assert path.is_socket(), "witness socket was not bound"
            answer = await asyncio.to_thread(_probe_loop_tick_socket, os.getpid(), home, 2.0)
            stop.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            return answer

        assert asyncio.run(scenario()) is True
    finally:
        shutil.rmtree(root, ignore_errors=True)
