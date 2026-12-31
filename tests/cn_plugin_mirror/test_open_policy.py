"""[CN-fork] P-235. Exercise the shipped policy declarations and gateway without live transports."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platform_registry import PlatformEntry, platform_registry
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner, MultiplexConfigError
from gateway.status import GatewayLiveness, flush_runtime_status_async, read_runtime_status
from tests.cn_plugin_mirror.conftest import load_mirror_plugin
from tests.gateway.test_startup_failed_platform_reports_degraded import _HealthyAdapter


@pytest.fixture
def policies(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in list(os.environ):
        if name.startswith(("WECOM_", "QQ_", "WEIXIN_", "WHATSAPP_", "YUANBAO_", "GATEWAY_ALLOW")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("HERMES_DESKTOP_MANAGED", raising=False)
    entries = {}
    for name in ("wecom", "qqbot", "weixin", "yuanbao"):
        module = load_mirror_plugin(name, "adapter" if name == "weixin" else "register")
        entry = PlatformEntry(source="plugin", **module.platform_kwargs())
        monkeypatch.setitem(platform_registry._entries, name, entry)
        entries[name] = entry
    return entries


async def _group_event(adapter, name, user, monkeypatch):
    """Feed each adapter its wire format and capture the event at the batch/dispatch boundary."""
    events = []
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "_enqueue_text_event", events.append)
        patch.setattr(adapter, "handle_message", AsyncMock(side_effect=events.append))
        if name == "wecom":
            await adapter._on_message({"body": {
                "chattype": "group", "chatid": "room", "from": {"userid": user},
                "msgtype": "text", "text": {"content": "@bot hello"},
            }})
        elif name == "qqbot":
            await adapter._handle_group_message({"group_openid": "room"}, "msg", "hello", {"member_openid": user}, "")
        elif name == "weixin":
            patch.setattr(adapter, "_poll_session", object())
            await adapter._process_message({"room_id": "room", "from_user_id": user,
                                            "item_list": [{"type": 1, "text_item": {"text": "@bot hello"}}]})
        else:
            patch.setattr(adapter, "_send_read_receipt", AsyncMock())
            await adapter._process_inbound({"isGroup": True, "chatId": "room", "senderId": user,
                                            "body": "@123 hello", "botIds": ["123"], "mentionedIds": ["123"]})
    event, = events
    assert (event.source.chat_type, event.source.user_id) == ("group", user)
    return event


@pytest.mark.parametrize("name,prefix", [
    ("wecom", "WECOM"), ("qqbot", "QQ"), ("weixin", "WEIXIN"), ("whatsapp", "WHATSAPP"),
])
@pytest.mark.asyncio
async def test_open_group_requires_a_sender_grant(policies, tmp_path, monkeypatch, name, prefix):
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    monkeypatch.setenv(f"{prefix}_DM_POLICY", "pairing")
    monkeypatch.setenv(f"{prefix}_GROUP_POLICY", "open")
    platform = Platform(name)
    cfg = PlatformConfig(enabled=True)
    runner = GatewayRunner(GatewayConfig(platforms={platform: cfg}, sessions_dir=tmp_path / "sessions"))
    adapter = WhatsAppAdapter(cfg) if name == "whatsapp" else policies[name].adapter_factory(cfg)
    monkeypatch.setattr(adapter, "connect", AsyncMock(return_value=True))
    monkeypatch.setattr(adapter, "disconnect", AsyncMock())
    monkeypatch.setattr(runner, "_create_adapter", lambda p, c: adapter)
    offer = AsyncMock()
    monkeypatch.setattr(runner, "_hm_offer_pairing_code", offer)

    async def group(user):
        event = await _group_event(adapter, name, user, monkeypatch)
        return await runner._hm_admit_event(event)

    try:
        assert await runner.start()
        assert not runner.should_exit_cleanly
        assert runner.adapters[platform] is adapter
        assert await group("stranger") is None
        offer.assert_not_awaited()
        assert adapter._is_dm_intake_allowed("stranger")
        dm = adapter.build_source(chat_id="stranger", chat_type="dm", user_id="stranger")
        assert await runner._hm_admit_event(MessageEvent(text="hello", message_type=MessageType.TEXT, source=dm)) is None
        offer.assert_awaited_once()

        code = runner.pairing_store.generate_code(name, "paired")
        assert code and runner.pairing_store.approve_code(name, code)
        assert await group("paired") is not None
        monkeypatch.setenv(f"{prefix}_ALLOWED_USERS", "listed")
        assert await group("listed") is not None
        assert await group("another") is None
    finally:
        await runner.stop()


@pytest.mark.parametrize("managed", [None, "0", "true"])
@pytest.mark.asyncio
async def test_unmanaged_open_dm_still_refuses_startup(policies, tmp_path, monkeypatch, managed):
    if managed is not None:
        monkeypatch.setenv("HERMES_DESKTOP_MANAGED", managed)
    monkeypatch.setenv("WECOM_DM_POLICY", "open")
    monkeypatch.setenv("QQ_ALLOW_ALL_USERS", "1")
    runner = GatewayRunner(GatewayConfig(platforms={Platform("wecom"): PlatformConfig(enabled=True)},
                                         sessions_dir=tmp_path / "sessions"))
    assert await runner.start()
    assert runner.should_exit_cleanly
    assert "wecom" in runner.exit_reason
    assert read_runtime_status()["gateway_state"] == "startup_failed"


def _healthy(platform, config):
    adapter = _HealthyAdapter()
    adapter.platform = platform
    adapter.config = config
    return adapter


@pytest.mark.asyncio
async def test_managed_boot_isolates_all_violations_and_reports_to_desktop(policies, tmp_path, monkeypatch):
    from hermes_cli.web_routers import messaging
    from hermes_cli.web_server_messaging import _build_catalog_entry

    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("WECOM_DM_POLICY", "open")
    monkeypatch.setenv("YUANBAO_GROUP_POLICY", "open")
    monkeypatch.setenv("QQ_GROUP_POLICY", "open")
    healthy = {Platform.LOCAL, Platform.API_SERVER, Platform("qqbot")}
    platforms = {p: PlatformConfig(enabled=True) for p in (Platform("wecom"), Platform("yuanbao"), *healthy)}
    runner = GatewayRunner(GatewayConfig(platforms=platforms, sessions_dir=tmp_path / "sessions"))
    create = Mock(side_effect=_healthy)
    monkeypatch.setattr(runner, "_create_adapter", create)
    exit_request = Mock(wraps=runner._request_clean_exit)
    monkeypatch.setattr(runner, "_request_clean_exit", exit_request)
    try:
        assert await runner.start()
        exit_request.assert_not_called()
        assert runner._running
        assert {call.args[0] for call in create.call_args_list} == healthy
        assert healthy <= runner.adapters.keys()
        state = read_runtime_status()
        for name, key in (("wecom", "WECOM_DM_POLICY"), ("yuanbao", "YUANBAO_GROUP_POLICY")):
            row = state["platforms"][name]
            assert row["state"] == "error" and row["needs_attention"]
            assert row["error_code"] == "open_policy_requires_allow_all"
            assert key in row["error_message"] and "GATEWAY_ALLOW_ALL_USERS" in row["error_message"]
        monkeypatch.setattr(messaging, "resolve_gateway_liveness", lambda **kw: GatewayLiveness(True, None, "health"))
        entry = _build_catalog_entry("wecom", policies["wecom"], {})
        creds = {"WECOM_BOT_ID": "test", "WECOM_SECRET": "test"}
        card = messaging._messaging_platform_payload(entry, creds, state, scoped=True)
        assert card["gateway_running"] and card["state"] == "error"
        assert card["error_code"] == "open_policy_requires_allow_all"
        assert "WECOM_ALLOW_ALL_USERS" in card["error_message"]
    finally:
        await runner.stop()


@pytest.mark.parametrize("opt_in", ["GATEWAY_ALLOW_ALL_USERS", "WECOM_ALLOW_ALL_USERS"])
@pytest.mark.parametrize("value", ["yes", " YES "])
def test_explicit_open_dm_opt_in_still_works(policies, monkeypatch, opt_in, value):
    from gateway.run import _own_policy_open_startup_violation

    cfg = PlatformConfig(enabled=True, extra={"dm_policy": "open"})
    monkeypatch.setenv(opt_in, value)
    assert policies["wecom"].adapter_factory(cfg)._open_dm_opted_in()
    assert _own_policy_open_startup_violation(GatewayConfig(platforms={Platform("wecom"): cfg})) is None
    assert cfg.enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [None, "work"])
async def test_managed_reconcile_isolates_and_recovers_only_the_changed_platform(
    policies, tmp_path, monkeypatch, profile,
):
    home = tmp_path / ".hermes"
    target = home / "profiles" / profile if profile else home
    target.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    if profile:
        monkeypatch.setenv("WECOM_ALLOW_ALL_USERS", "true")  # belongs only to the primary
    wecom, qq = Platform("wecom"), Platform("qqbot")
    key = "work:wecom" if profile else "wecom"
    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", lambda *a, **kw: [])
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=bool(profile), loaded_from_home=True,
                                         sessions_dir=home / "sessions"))
    monkeypatch.setattr(runner, "_create_adapter", _healthy)
    runner._running = True
    runner._served_profile_homes = {"default": home}
    if profile:
        runner._served_profile_homes[profile] = target
    runner._served_profile_signatures = {}

    async def apply(policy, *, enabled=True):
        (target / "config.yaml").write_text(
            f"platforms:\n  wecom:\n    enabled: {str(enabled).lower()}\n    dm_policy: {policy}\n"
            "  qqbot:\n    enabled: true\n    group_policy: open\n", encoding="utf-8")
        receipt = await runner.reconcile_profile_platforms(profile, reason="test")
        assert receipt["applied"], receipt
        if not enabled:
            assert receipt["platforms"]["wecom"] == "disabled"
            assert "wecom" not in receipt["reasons"]
        elif policy == "open":
            assert receipt["platforms"]["wecom"] == "unavailable"
            assert "WECOM_DM_POLICY" in receipt["reasons"]["wecom"]
        else:
            assert receipt["platforms"]["wecom"] == "connected"
            assert "wecom" not in receipt["reasons"]
        assert runner._running and not runner.should_exit_cleanly
        await flush_runtime_status_async()
        return runner._profile_adapters[profile] if profile else runner.adapters

    try:
        active = await apply("pairing")
        healthy = active[qq]
        assert wecom in active
        active = await apply("open")
        assert wecom not in active and active[qq] is healthy
        row = read_runtime_status()["platforms"][key]
        assert row["error_code"] == "open_policy_requires_allow_all"
        assert row["state"] == "error" and "WECOM_ALLOW_ALL_USERS" in row["error_message"]
        active = await apply("open", enabled=False)
        assert wecom not in active and active[qq] is healthy
        row = read_runtime_status()["platforms"][key]
        assert row["state"] == "disabled" and not row["needs_attention"] and not row.get("error_code")
        active = await apply("pairing")
        assert wecom in active and active[qq] is healthy
        assert not read_runtime_status()["platforms"].get(key, {}).get("error_code")
    finally:
        await runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False])
async def test_secondary_boot_uses_only_its_own_opt_in(policies, tmp_path, monkeypatch, managed):
    profile = tmp_path / "profiles" / "work"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(
        "platforms:\n  wecom:\n    enabled: true\n  qqbot:\n    enabled: true\n", encoding="utf-8")
    (profile / ".env").write_text("WECOM_DM_POLICY=open\n", encoding="utf-8")
    monkeypatch.setenv("WECOM_ALLOW_ALL_USERS", "true")
    if managed:
        monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", lambda *a, **kw: [])
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=tmp_path / "sessions"))
    monkeypatch.setattr(runner, "_create_adapter", _healthy)
    if not managed:
        with pytest.raises(MultiplexConfigError, match="wecom"):
            await runner._load_secondary_profile_config("work", profile)
        return
    try:
        assert await runner._start_one_profile_adapters("work", profile, {}) == 1
        assert set(runner._profile_adapters["work"]) == {Platform("qqbot")}
        assert not runner.should_exit_cleanly
        await flush_runtime_status_async()
        rows = read_runtime_status()["platforms"]
        assert rows["work:wecom"]["error_code"] == "open_policy_requires_allow_all"
        assert "wecom" not in rows
    finally:
        await runner.stop()


@pytest.mark.parametrize("name,prefix", [
    ("wecom", "WECOM"), ("qqbot", "QQ"), ("weixin", "WEIXIN"), ("whatsapp", "WHATSAPP"),
])
@pytest.mark.parametrize("yaml_dm,env_dm", [("pairing", "open"), ("open", "pairing")])
def test_startup_uses_the_adapters_effective_dm_policy(policies, monkeypatch, name, prefix, yaml_dm, env_dm):
    from gateway.run import _own_policy_open_startup_violation
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    monkeypatch.setenv(f"{prefix}_DM_POLICY", env_dm)
    cfg = PlatformConfig(enabled=True, extra={"dm_policy": yaml_dm})
    adapter = WhatsAppAdapter(cfg) if name == "whatsapp" else policies[name].adapter_factory(cfg)
    assert adapter._dm_policy == (yaml_dm if name == "wecom" else env_dm)
    reason = _own_policy_open_startup_violation(GatewayConfig(platforms={Platform(name): cfg}))
    assert bool(reason) == (adapter._dm_policy == "open")


@pytest.mark.parametrize("fields", [{}, {"open_policy_errors": None}])
def test_managed_startup_initializes_policy_errors_on_custom_configs(policies, monkeypatch, fields):
    from gateway.run import _own_policy_open_startup_violation

    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    platforms = {Platform(p): PlatformConfig(enabled=True, extra={"dm_policy": "open"}) for p in ("wecom", "qqbot")}
    config = SimpleNamespace(platforms=platforms, **fields)
    assert _own_policy_open_startup_violation(config) is None
    assert set(config.open_policy_errors) == {"wecom", "qqbot"}
    assert all(not cfg.enabled for cfg in platforms.values())


def test_secondary_policy_receipt_keeps_the_reasons_at_apply_time(policies, tmp_path):
    config = GatewayConfig()
    config.open_policy_errors["wecom"] = "missing consent"
    runner = object.__new__(GatewayRunner)
    runner._served_profile_homes = {"work": tmp_path}
    runner._profile_configs = {"work": config}
    runner._profile_adapters = {}
    receipt = runner._close_profile_receipts({"work": set()}, {})["work"]
    config.open_policy_errors.clear()
    assert receipt["reasons"] == {"wecom": "missing consent"}
    assert runner.platform_change_ledger.drain("work")["reasons"] == receipt["reasons"]


@pytest_asyncio.fixture
async def managed_primary(policies, tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", lambda *a, **kw: [])
    (home / "config.yaml").write_text("platforms:\n  wecom:\n    enabled: true\n", encoding="utf-8")
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, loaded_from_home=True,
                                         sessions_dir=home / "sessions"))
    runner._running = True
    monkeypatch.setattr(runner, "_ensure_reconnect_watcher_running", lambda: None)
    try:
        yield runner, home, Platform("wecom")
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_multiplex_retry_after_fix_uses_the_repaired_primary_policy(managed_primary, policies, monkeypatch):
    runner, home, wecom = managed_primary
    monkeypatch.setenv("WECOM_DM_POLICY", "open")
    (home / ".env").write_text("WECOM_DM_POLICY=open\n", encoding="utf-8")
    runner.config.platforms[wecom] = PlatformConfig(enabled=True)
    assert not runner._start_check_access_policy()
    assert "wecom" in runner.config.open_policy_errors

    def create(platform, config):
        adapter = policies[platform.value].adapter_factory(config)

        async def _connect(*, is_reconnect: bool = False):
            adapter._ws_connected = True
            return True

        adapter.connect = AsyncMock(side_effect=_connect)
        adapter.disconnect = AsyncMock()
        return adapter

    monkeypatch.setattr(runner, "_create_adapter", create)
    monkeypatch.setattr(runner, "_connect_initial_adapter_with_timeout", AsyncMock(return_value=False))
    (home / ".env").write_text("WECOM_DM_POLICY=pairing\n", encoding="utf-8")
    receipt = await runner.reconcile_profile_platforms(None, reason="fix")
    assert receipt["platforms"]["wecom"] == "retrying"
    assert not runner.config.open_policy_errors
    await runner._reconnect_failed_platform(wecom, runner._failed_platforms[wecom]["next_retry"])
    assert wecom in runner.adapters and wecom not in runner._failed_platforms
    assert runner.adapters[wecom]._dm_policy == "pairing"
    assert os.environ["WECOM_DM_POLICY"] == "open"
    await flush_runtime_status_async()
    row = read_runtime_status()["platforms"]["wecom"]
    assert row["state"] == "connected" and not row.get("error_code")


@pytest.mark.asyncio
async def test_multiplex_retry_blocks_newly_open_primary_before_connect(managed_primary, monkeypatch):
    runner, home, wecom = managed_primary
    monkeypatch.setenv("WECOM_DM_POLICY", "pairing")
    (home / ".env").write_text("WECOM_DM_POLICY=pairing\n", encoding="utf-8")
    create = Mock(side_effect=_healthy)
    monkeypatch.setattr(runner, "_create_adapter", create)
    monkeypatch.setattr(runner, "_connect_initial_adapter_with_timeout", AsyncMock(return_value=False))
    await runner.reconcile_profile_platforms(None, reason="start")
    create.reset_mock()
    (home / ".env").write_text("WECOM_DM_POLICY=open\n", encoding="utf-8")
    await runner._reconnect_failed_platform(wecom, runner._failed_platforms[wecom]["next_retry"])
    create.assert_not_called()
    assert wecom not in runner._failed_platforms and wecom not in runner.adapters
    assert "WECOM_DM_POLICY" in runner.config.open_policy_errors["wecom"]
    await flush_runtime_status_async()
    assert read_runtime_status()["platforms"]["wecom"]["error_code"] == "open_policy_requires_allow_all"


@pytest.mark.asyncio
@pytest.mark.parametrize("disable", [True, False], ids=["disabled", "removed"])
async def test_retry_policy_error_clears_on_primary_reconcile(managed_primary, monkeypatch, disable):
    runner, home, wecom = managed_primary
    monkeypatch.setenv("WECOM_DM_POLICY", "open")
    (home / ".env").write_text("WECOM_DM_POLICY=open\n", encoding="utf-8")
    runner._failed_platforms[wecom] = {"config": PlatformConfig(enabled=True), "next_retry": 0, "attempts": 0}
    await runner._reconnect_failed_platform(wecom, 1)
    await flush_runtime_status_async()
    assert read_runtime_status()["platforms"]["wecom"]["error_code"] == "open_policy_requires_allow_all"
    (home / "config.yaml").write_text("platforms:\n  wecom:\n    enabled: false\n" if disable else "{}\n",
                                      encoding="utf-8")
    receipt = await runner.reconcile_profile_platforms(None, reason="remove")
    assert receipt["applied"] and "wecom" not in receipt["reasons"]
    await flush_runtime_status_async()
    row = read_runtime_status()["platforms"]["wecom"]
    assert row["state"] == "disabled" and not row["needs_attention"]
    assert not row.get("error_code") and not row.get("error_message")
    assert "wecom" not in runner.config.open_policy_errors


@pytest.mark.asyncio
@pytest.mark.parametrize("multiplex,file_backed", [(False, True), (True, False)])
async def test_reconnect_cannot_reopen_an_isolated_platform(policies, tmp_path, monkeypatch, multiplex, file_backed):
    """An already queued retry can see the edit before the next config rescan."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("WECOM_DM_POLICY", "open")
    wecom = Platform("wecom")
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions", multiplex_profiles=multiplex,
                                         loaded_from_home=file_backed))
    create = Mock(side_effect=_healthy)
    monkeypatch.setattr(runner, "_create_adapter", create)
    runner._failed_platforms[wecom] = {"config": PlatformConfig(enabled=True), "next_retry": 0, "attempts": 0}
    target = tmp_path / "profiles" / "work"
    target.mkdir(parents=True)
    (target / "config.yaml").write_text("platforms:\n  wecom:\n    enabled: true\n    dm_policy: open\n", encoding="utf-8")
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: target)
    try:
        await runner._reconnect_failed_platform(wecom, 1)
        assert await runner._secondary_reconnect_attempt("work", wecom) == (None, None)
        create.assert_not_called()
        assert wecom not in runner._failed_platforms
        await flush_runtime_status_async()
        rows = read_runtime_status()["platforms"]
        for key in ("wecom", "work:wecom"):
            assert rows[key]["error_code"] == "open_policy_requires_allow_all"
    finally:
        await runner.stop()
