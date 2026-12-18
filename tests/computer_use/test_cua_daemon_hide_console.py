"""[CN-fork] P-133 (#254): the embedded cua-driver daemon spawns without a visible Windows console.

``_EmbeddedCuaDaemon.start()`` hands ``creationflags=windows_hide_flags()`` to ``spawn_owned`` (which keeps it
and adds its own suspend flag), matching every other cua-driver spawn in ``tools/computer_use``.
"""

from unittest.mock import MagicMock

import pytest


@pytest.mark.platforms("windows")
def test_embedded_daemon_start_hides_its_console(monkeypatch):
    from hermes_cli._subprocess_compat import windows_hide_flags
    from tools.computer_use import cua_backend_daemon as daemon_mod

    captured = {}

    def fake_spawn_owned(argv, *, purpose, **kwargs):
        captured.update(purpose=purpose, creationflags=kwargs.get("creationflags"))
        proc = MagicMock()
        proc.poll.return_value = None
        return proc

    monkeypatch.setattr(daemon_mod._driver, "_resolve_mcp_invocation", lambda cmd: ("cua-driver", []))
    monkeypatch.setattr(daemon_mod._driver, "_mcp_args_with_overlay_flag", lambda args, **kw: list(args))
    monkeypatch.setattr(daemon_mod._EmbeddedCuaDaemon, "_sanitized_env", lambda self: {})
    monkeypatch.setattr(daemon_mod._EmbeddedCuaDaemon, "_socket_ready", lambda self, env: True)
    monkeypatch.setattr(daemon_mod, "spawn_owned", fake_spawn_owned)
    monkeypatch.setattr(daemon_mod.threading, "Thread", MagicMock())  # no stderr drain on the fake process

    daemon = daemon_mod._EmbeddedCuaDaemon("cua-driver", "unrestricted")
    daemon.start()

    assert daemon._running is True
    assert captured["purpose"] == "cua-driver-embedded"
    assert captured["creationflags"] == windows_hide_flags() != 0
