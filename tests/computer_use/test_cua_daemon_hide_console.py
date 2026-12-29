"""Regression for #254: the embedded cua-driver daemon must spawn without a
visible Windows console window.

``_EmbeddedCuaDaemon.start()`` forwards ``creationflags=windows_hide_flags()``
to both spawn doors (``subprocess.Popen`` on macOS, ``spawn_owned`` elsewhere),
so the daemon (and every console-subsystem child it starts) gets a hidden
console instead of flashing a window in front of the user.
"""

from unittest.mock import MagicMock

import pytest

CREATE_NO_WINDOW = 0x08000000


def _patch_windows_hide_flags(monkeypatch, module):
    monkeypatch.setattr(
        module, "windows_hide_flags", lambda: CREATE_NO_WINDOW, raising=False
    )


@pytest.mark.platforms("not macos")
def test_embedded_daemon_start_hides_console(monkeypatch):
    from tools.computer_use import cua_backend_daemon as daemon_mod

    captured = {}

    def fake_spawn_owned(argv, *, purpose, **kwargs):
        captured["argv"] = argv
        captured["purpose"] = purpose
        captured["creationflags"] = kwargs.get("creationflags")
        proc = MagicMock()
        proc.poll.return_value = None
        return proc

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["creationflags"] = kwargs.get("creationflags")
        proc = MagicMock()
        proc.poll.return_value = None
        return proc

    _patch_windows_hide_flags(monkeypatch, daemon_mod)
    monkeypatch.setattr(
        daemon_mod._driver, "resolve_cua_driver_cmd", lambda override=None: "cua-driver"
    )
    monkeypatch.setattr(
        daemon_mod._driver,
        "_resolve_mcp_invocation",
        lambda cmd: ("cua-driver", []),
    )
    monkeypatch.setattr(
        daemon_mod._driver, "_mcp_args_with_overlay_flag", lambda args, **kw: list(args)
    )
    monkeypatch.setattr(
        daemon_mod._EmbeddedCuaDaemon, "_sanitized_env", lambda self: {}
    )
    monkeypatch.setattr(
        daemon_mod._EmbeddedCuaDaemon, "_socket_ready", lambda self, env: True
    )
    monkeypatch.setattr(daemon_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(daemon_mod, "spawn_owned", fake_spawn_owned)
    # The stderr drain thread must not touch the fake process's streams.
    monkeypatch.setattr(daemon_mod.threading, "Thread", MagicMock())

    daemon = daemon_mod._EmbeddedCuaDaemon("cua-driver", "unrestricted")
    daemon.start()

    assert daemon._running is True
    assert captured["creationflags"] == CREATE_NO_WINDOW