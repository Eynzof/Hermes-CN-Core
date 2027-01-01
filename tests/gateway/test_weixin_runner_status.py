"""[CN-fork] P-213 R2 (P1-3 + P2): real GatewayRunner startup/reconnect status persistence for Weixin.

Verifies against on-disk ``gateway_state.json`` (via ``gateway.status.read_runtime_status``):
1. With zero poll failures, ``GatewayRunner._start_aggregate_connect_results`` and
   ``GatewayRunner._install_reconnected_adapter`` keep ``connecting`` (never stamping ``retrying``
   or ``connected``) while ``WeixinAdapter`` awaits its first valid ``getUpdates`` response, then
   persist ``connected`` once that first valid response arrives.
2. If an adapter enters ``fatal`` (e.g. ``-14`` session expired or non-retryable fatal) after
   ``connect()`` returned ``True`` but before ``_start_aggregate_connect_results`` or
   ``_install_reconnected_adapter`` runs, neither runner path overwrites status back to
   ``connected`` nor leaves the dead adapter registered in ``runner.adapters``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import run as gateway_run
from gateway import status as gateway_status
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platform_registry import PlatformEntry, platform_registry
from tests.cn_plugin_mirror.conftest import load_mirror_plugin


class _FakeSession:
    closed = False

    async def close(self):
        self.closed = True


def _make_runner(tmp_path, platform, platform_config):
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(
        platforms={platform: platform_config},
        sessions_dir=tmp_path / "sessions",
    )
    runner.adapters = {}
    runner.delivery_router = SimpleNamespace(adapters=runner.adapters)
    runner._failed_platforms = {}
    runner._startup_ownership_conflict = False
    runner._background_tasks = set()
    runner._sync_voice_mode_state_to_adapter = Mock()
    runner._bind_voice_input_callback = Mock()
    runner._schedule_restart_notice_replay = Mock()
    runner._redeliver_failed_obligations_for_platform = AsyncMock()
    runner._schedule_resume_pending_sessions = Mock()
    runner._startup_retry_entry = lambda p, a, c, queued=False: {
        "config": c, "attempts": 0, "next_retry": 0.0, "queued": queued,
    }
    return runner


@pytest.fixture
def weixin_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_status, "_runtime_status_state_path", None)
    monkeypatch.setattr(gateway_status, "_runtime_status_state", None)
    monkeypatch.setattr("gateway.channel_directory.build_channel_directory", AsyncMock())

    weixin = load_mirror_plugin("weixin", "adapter")
    platform_registry._entries.pop("weixin", None)
    platform_registry.register(PlatformEntry(source="plugin", **weixin.platform_kwargs()))
    monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a, **k: "")
    monkeypatch.setattr(weixin, "_save_sync_buf", lambda *a, **k: None)
    monkeypatch.setattr(weixin, "_new_session", lambda **kwargs: _FakeSession())
    monkeypatch.setattr(weixin, "check_weixin_requirements", lambda: True)
    return weixin, Platform("weixin")


def _build_weixin_adapter(weixin, monkeypatch):
    cfg = PlatformConfig(enabled=True, token="wx-runner-test-token", extra={"account_id": "acc-runner"})
    adapter = weixin.WeixinAdapter(cfg)
    monkeypatch.setattr(adapter, "_acquire_platform_lock", lambda *_a, **_k: True)
    monkeypatch.setattr(adapter, "_release_platform_lock", lambda *_a, **_k: None)
    monkeypatch.setattr(adapter, "_wire_plugin_handlers", lambda *_a, **_k: None)
    return cfg, adapter


@pytest.mark.asyncio
async def test_startup_preserves_connecting_at_zero_failures_in_gateway_state_json(
    tmp_path, monkeypatch, weixin_env
):
    weixin, platform = weixin_env
    poll_gate = asyncio.Event()
    first_poll_started = asyncio.Event()
    second_poll_started = asyncio.Event()
    calls = 0

    async def fake_get_updates(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_poll_started.set()
            await poll_gate.wait()
            return {"ret": 0, "msgs": []}
        second_poll_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    cfg, adapter = _build_weixin_adapter(weixin, monkeypatch)
    runner = _make_runner(tmp_path, platform, cfg)

    assert await adapter.connect() is True
    await asyncio.wait_for(first_poll_started.wait(), timeout=2.0)

    retryable_errs: list[str] = []
    nonretryable_errs: list[str] = []
    connected = await runner._start_aggregate_connect_results(
        [(platform, adapter, cfg, "ok", None)], retryable_errs, nonretryable_errs
    )
    assert connected == 1
    assert retryable_errs == [] and nonretryable_errs == []
    assert await gateway_status.flush_runtime_status_async(timeout=2.0)

    state = gateway_status.read_runtime_status()
    assert state is not None
    wx = state["platforms"]["weixin"]
    assert wx["state"] == "connecting", f"expected connecting at 0 failures, got {wx!r}"
    assert wx.get("error_code") is None
    assert wx.get("error_message") is None

    # First valid poll completes -> transitions to connected on disk.
    poll_gate.set()
    await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
    assert await gateway_status.flush_runtime_status_async(timeout=2.0)

    state_after = gateway_status.read_runtime_status()
    assert state_after is not None
    assert state_after["platforms"]["weixin"]["state"] == "connected"
    assert state_after["platforms"]["weixin"].get("error_code") is None

    await adapter.disconnect()


@pytest.mark.asyncio
async def test_reconnect_preserves_connecting_at_zero_failures_in_gateway_state_json(
    tmp_path, monkeypatch, weixin_env
):
    weixin, platform = weixin_env
    poll_gate = asyncio.Event()
    first_poll_started = asyncio.Event()

    async def fake_get_updates(*args, **kwargs):
        first_poll_started.set()
        await poll_gate.wait()
        return {"ret": 0, "msgs": []}

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    cfg, adapter = _build_weixin_adapter(weixin, monkeypatch)
    runner = _make_runner(tmp_path, platform, cfg)
    runner._failed_platforms[platform] = {"config": cfg, "attempts": 1, "next_retry": 0.0}

    assert await adapter.connect(is_reconnect=True) is True
    await asyncio.wait_for(first_poll_started.wait(), timeout=2.0)

    await runner._install_reconnected_adapter(platform, adapter)
    assert await gateway_status.flush_runtime_status_async(timeout=2.0)

    state = gateway_status.read_runtime_status()
    assert state is not None
    wx = state["platforms"]["weixin"]
    assert wx["state"] == "connecting", f"expected connecting on reconnect at 0 failures, got {wx!r}"
    assert wx.get("error_code") is None
    assert wx.get("error_message") is None

    await adapter.disconnect()


@pytest.mark.asyncio
async def test_startup_and_reconnect_do_not_overwrite_early_fatal_with_connected(
    tmp_path, monkeypatch, weixin_env
):
    weixin, platform = weixin_env

    # Scenario 1: connect() returned True, poll got {"ret": 0} then immediately -14 expired BEFORE
    # _start_aggregate_connect_results aggregated sibling platform connects.
    expired_done = asyncio.Event()
    responses = [{"ret": 0, "msgs": []}, {"ret": weixin.SESSION_EXPIRED_ERRCODE, "errmsg": "expired"}]

    async def fake_get_updates(*args, **kwargs):
        if responses:
            return responses.pop(0)
        return {"ret": 0, "msgs": []}

    monkeypatch.setattr(weixin, "_get_updates", fake_get_updates)
    cfg, adapter = _build_weixin_adapter(weixin, monkeypatch)
    adapter.set_fatal_error_handler(lambda _a: expired_done.set())
    runner = _make_runner(tmp_path, platform, cfg)

    assert await adapter.connect() is True
    await asyncio.wait_for(expired_done.wait(), timeout=2.0)
    assert adapter.has_fatal_error is True

    retryable_errs: list[str] = []
    nonretryable_errs: list[str] = []
    connected = await runner._start_aggregate_connect_results(
        [(platform, adapter, cfg, "ok", None)], retryable_errs, nonretryable_errs
    )
    assert connected == 0
    assert platform not in runner.adapters
    assert await gateway_status.flush_runtime_status_async(timeout=2.0)

    state = gateway_status.read_runtime_status()
    assert state is not None
    wx = state["platforms"]["weixin"]
    assert wx["state"] == "fatal"
    assert not retryable_errs and nonretryable_errs
    assert platform not in runner._failed_platforms
    assert wx["error_code"] == "weixin_session_expired"

    # Scenario 2: _install_reconnected_adapter sees an already-fatal (non-retryable) adapter.
    cfg2, adapter2 = _build_weixin_adapter(weixin, monkeypatch)
    adapter2._set_fatal_error("weixin_auth_permanent", "permanent auth error", retryable=False)
    runner2 = _make_runner(tmp_path, platform, cfg2)
    runner2._failed_platforms[platform] = {"config": cfg2, "attempts": 1, "next_retry": 0.0}

    await runner2._install_reconnected_adapter(platform, adapter2)
    assert platform not in runner2.adapters
    assert platform not in runner2._failed_platforms
    assert await gateway_status.flush_runtime_status_async(timeout=2.0)

    state2 = gateway_status.read_runtime_status()
    assert state2 is not None
    wx2 = state2["platforms"]["weixin"]
    assert wx2["state"] == "fatal"
    assert wx2["error_code"] == "weixin_auth_permanent"
