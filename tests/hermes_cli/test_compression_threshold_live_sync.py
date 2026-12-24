"""Live sync of compression.threshold onto resident agents (CXV-08 / P-151).

Updating ``compression.threshold`` via ``PUT /api/config`` (or editing the
profile's ``config.yaml`` on disk) must refresh the profile's live agents'
``context_compressor.threshold_tokens`` immediately without touching other
profiles or invalidating ``_cached_system_prompt``.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_cli.config as config_mod
from agent.context_compressor import ContextCompressor
from tests.gateway import test_tui_session_reads as reads

owner = reads.owner


def _make_live_agent(context_length: int = 200_000, threshold: float = 0.75):
    compressor = ContextCompressor(
        model="fake/model",
        threshold_percent=threshold,
        quiet_mode=True,
        config_context_length=context_length,
    )
    assert compressor.threshold_tokens == int(context_length * threshold)
    return SimpleNamespace(
        model="fake/model",
        provider="custom",
        base_url="",
        platform="desktop",
        session_id="live-sid",
        pass_session_id=False,
        tools=[],
        valid_tool_names=set(),
        enabled_toolsets=None,
        disabled_toolsets=None,
        load_soul_identity=False,
        skip_context_files=True,
        _tool_use_enforcement=False,
        _memory_manager=None,
        _memory_store=None,
        _memory_enabled=False,
        _user_profile_enabled=False,
        _plugin_system_prompt_sections_snapshot=(),
        _cached_system_prompt="frozen-system-prompt",
        compression_enabled=True,
        context_compressor=compressor,
    )


def _live_session(sid: str, agent, profile_home: Path | None) -> dict:
    return {
        "session_key": sid,
        "agent": agent,
        "history": [],
        "history_lock": threading.Lock(),
        "running": False,
        "profile_home": str(profile_home) if profile_home is not None else None,
    }


def test_put_config_syncs_compression_threshold_only_for_owning_profile_and_keeps_prompt_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from starlette.testclient import TestClient
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from tui_gateway import server

    default_home = tmp_path / ".hermes"
    secondary_home = default_home / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    (default_home / "config.yaml").write_text(
        "model:\n  default: fake/model\n  provider: custom\n  context_length: 200000\ncompression:\n  threshold: 0.75\n",
        encoding="utf-8",
    )
    (secondary_home / "config.yaml").write_text(
        "model:\n  default: fake/model\n  provider: custom\n  context_length: 200000\ncompression:\n  threshold: 0.75\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(server, "_hermes_home", default_home)
    server._cfg_cache = server._cfg_sig = server._cfg_path = None
    config_mod._LOAD_CONFIG_CACHE.clear()
    config_mod._RAW_CONFIG_CACHE.clear()

    default_agent = _make_live_agent(200_000, 0.75)
    secondary_agent = _make_live_agent(200_000, 0.75)
    default_sid = "sid-default-live"
    secondary_sid = "sid-secondary-live"

    with server._sessions_lock:
        saved_sessions = dict(server._sessions)
        server._sessions[default_sid] = _live_session(default_sid, default_agent, None)
        server._sessions[secondary_sid] = _live_session(secondary_sid, secondary_agent, secondary_home)

    client = TestClient(app, raise_server_exceptions=False)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    try:
        resp = client.put("/api/config", json={"config": {"compression": {"threshold": 0.85}}})
        assert resp.status_code == 200, resp.text

        # Default profile's live agent updates immediately; prompt cache stays untouched.
        assert default_agent.context_compressor.threshold_tokens == 170_000
        assert default_agent._cached_system_prompt == "frozen-system-prompt"
        # Secondary profile is strictly isolated.
        assert secondary_agent.context_compressor.threshold_tokens == 150_000

        # Updating secondary profile updates ONLY secondary's live agent.
        resp2 = client.put(
            "/api/config",
            json={"config": {"compression": {"threshold": 0.90}}, "profile": "secondary"},
        )
        assert resp2.status_code == 200, resp2.text
        assert secondary_agent.context_compressor.threshold_tokens == 180_000
        assert default_agent.context_compressor.threshold_tokens == 170_000

        # session.context_inventory reports the updated live threshold for each profile.
        inv_default = server._methods["session.context_inventory"]("r1", {"session_id": default_sid})
        inv_secondary = server._methods["session.context_inventory"]("r2", {"session_id": secondary_sid})
        assert inv_default["result"]["compression"]["threshold_tokens"] == 170_000
        assert inv_secondary["result"]["compression"]["threshold_tokens"] == 180_000
    finally:
        with server._sessions_lock:
            server._sessions.clear()
            server._sessions.update(saved_sessions)
        server._cfg_cache = server._cfg_sig = server._cfg_path = None
        config_mod._LOAD_CONFIG_CACHE.clear()
        config_mod._RAW_CONFIG_CACHE.clear()


@pytest.mark.asyncio
async def test_gateway_context_inventory_syncs_resident_agent_threshold_from_disk(owner):
    """When a resident agent is hosted by the gateway SessionAuthority, editing compression.threshold
    on disk must be reflected on the next session.context_inventory read and on the live compressor."""
    (owner.home / "config.yaml").write_text(
        "model:\n  default: fake/model\n  provider: custom\n  context_length: 200000\ncompression:\n  threshold: 0.75\n",
        encoding="utf-8",
    )
    sid = (await owner.call("session.create", request_id="cxv08-gw", source="tui", cwd=str(owner.workdir)))[
        "session_id"
    ]
    agent = _make_live_agent(200_000, 0.75)
    owner.authority.runner._cached_agent_for = lambda route: agent

    before = await owner.call("session.context_inventory", session_id=sid)
    assert before["compression"]["threshold_tokens"] == 150_000

    (owner.home / "config.yaml").write_text(
        "model:\n  default: fake/model\n  provider: custom\n  context_length: 200000\ncompression:\n  threshold: 0.85\n",
        encoding="utf-8",
    )

    after = await owner.call("session.context_inventory", session_id=sid)
    assert after["compression"]["threshold_tokens"] == 170_000
    assert agent.context_compressor.threshold_tokens == 170_000
    assert agent._cached_system_prompt == "frozen-system-prompt"
