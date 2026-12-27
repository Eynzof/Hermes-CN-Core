"""Dashboard gateway subprocess actions must strip ``HERMES_YOLO_MODE`` (P-192).

A dashboard started with ``--yolo`` / ``HERMES_YOLO_MODE=1`` for one profile must never pass
process-global YOLO auto-approval to a gateway subprocess (``gateway restart``,
``-p default gateway restart``, or ``-p <profile> gateway restart``), which can multiplex
and serve every profile on the host. Mirrors ``gateway_runtime_start.DAEMON_STRIPPED_ENV``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def profile_homes(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    for name in ("alice", "bob"):
        profile_dir = root / "profiles" / name
        profile_dir.mkdir(parents=True)
        (profile_dir / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    import hermes_constants
    monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
    return root


@pytest.mark.parametrize("launch_profile", [None, "alice"])
@pytest.mark.parametrize("subcommand", [
    ["gateway", "restart"],
    ["-p", "default", "gateway", "restart"],
    ["-p", "bob", "gateway", "restart"],
    ["--profile=bob", "gateway", "start"],
])
def test_gateway_action_env_strips_hermes_yolo_mode(profile_homes, monkeypatch, launch_profile, subcommand):
    """When parent dashboard carries ``HERMES_YOLO_MODE=1``, gateway subprocess envs drop it."""
    import hermes_constants
    from hermes_cli.web_server_gateway import _profile_action_environment

    launch_home = profile_homes if launch_profile is None else profile_homes / "profiles" / launch_profile
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
    monkeypatch.setenv("HERMES_YOLO_MODE", "1")
    monkeypatch.setenv("HERMES_KEEP_SENTINEL", "preserved")

    env = _profile_action_environment(subcommand)

    assert not any(key.upper() == "HERMES_YOLO_MODE" for key in env), (
        f"HERMES_YOLO_MODE leaked into {subcommand!r} env"
    )
    assert env.get("HERMES_KEEP_SENTINEL") == "preserved"
    assert os.environ.get("HERMES_YOLO_MODE") == "1"


def test_gateway_action_env_strips_lowercase_yolo_mode_key(profile_homes, monkeypatch):
    """Case-folded env stripping also drops lowercase ``hermes_yolo_mode`` (Windows parity)."""
    from hermes_cli.web_server_gateway import _profile_action_environment

    monkeypatch.setenv("hermes_yolo_mode", "1")
    for subcommand in (
        ["gateway", "restart"],
        ["-p", "default", "gateway", "restart"],
        ["-p", "bob", "gateway", "restart"],
    ):
        env = _profile_action_environment(subcommand)
        assert not any(key.upper() == "HERMES_YOLO_MODE" for key in env)
