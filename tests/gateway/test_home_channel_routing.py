"""Runtime-profile Home selection, including a satellite with no adapter of its own."""
import asyncio
import os
from unittest.mock import AsyncMock

import hermes_yaml as yaml
import pytest

from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig
from gateway.platform_registry import PlatformEntry, platform_registry
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_platform_reconcile import plan_platform_changes, platform_build_print, publish_runner_owned_settings
from gateway.session import SessionSource, SessionStore
from gateway.session_identity import RoutingIdentity
from hermes_cli.profile_env import invalidate_env_file_cache


@pytest.fixture()
def qq(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    platform_registry.register(PlatformEntry(
        name="qqbot", label="QQ Bot", adapter_factory=lambda cfg: None, check_fn=lambda: True,
        cron_deliver_env_var="QQBOT_HOME_CHANNEL", source="plugin"))
    try:
        yield Platform("qqbot")
    finally:
        platform_registry.unregister("qqbot")


@pytest.fixture()
def routed(qq, tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "research"
    home.mkdir(parents=True)
    for root in (tmp_path, home):
        (root / "config.yaml").write_text("model: test\n", encoding="utf-8")
    (tmp_path / ".env").write_text("QQ_HOME_CHANNEL=launch\n", encoding="utf-8")
    monkeypatch.setenv("QQBOT_HOME_CHANNEL", "launch")
    runner = GatewayRunner.__new__(GatewayRunner)
    launch = HomeChannel(qq, "launch", "Launch")
    runner.config = GatewayConfig(multiplex_profiles=True, platforms={qq: PlatformConfig(enabled=True, home_channel=launch)})
    runner._primary_profile_name = "default"
    runner._profile_configs = {"research": GatewayConfig()}
    runner._served_profile_homes = {"research": home}
    runner._deliver_platform_notice = AsyncMock()
    runner.session_store = SessionStore(sessions_dir=tmp_path / "sessions", config=runner.config)

    def source(chat_id, chat_type="dm"):
        msg = SessionSource(platform=qq, profile="research", user_id="user", chat_id=chat_id, chat_type=chat_type)
        msg._identity = RoutingIdentity("default", "research", tmp_path, home)
        return msg

    yield runner, home, source
    assert runner.config.get_home_channel(qq) == launch
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "model: test\n"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "QQ_HOME_CHANNEL=launch\n"
    assert os.environ["QQBOT_HOME_CHANNEL"] == "launch"


@pytest.mark.asyncio
async def test_routed_sethome_removes_only_home_aliases_without_enabling_shared_bot(routed, qq):
    from gateway.run import _profile_runtime_scope

    runner, home, source = routed
    keep = "# keep\nQQBOT_APP_ID=stub\nWEIXIN_HOME_CHANNEL=untouched\n"
    aliases = "".join(f"export {prefix}_HOME_CHANNEL{suffix} = old\n"
                      for prefix in ("QQBOT", "QQ") for suffix in ("", "_NAME", "_THREAD_ID"))
    (home / ".env").write_text(keep + aliases, encoding="utf-8")
    with _profile_runtime_scope(home, hydrate_secrets=False):
        await runner._handle_set_home_command(MessageEvent(text="/sethome", source=source("new")))
    assert (home / ".env").read_text(encoding="utf-8") == keep
    block = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))["platforms"]["qqbot"]
    assert block["home_channel"]["source"] == "explicit"
    assert block["home_channel"]["chat_id"] == "new" and not block.get("enabled")
    assert runner._profile_configs["research"].get_home_channel(qq).chat_id == "new"


@pytest.mark.asyncio
async def test_authorized_first_dm_claims_only_its_runtime_profile_once(routed, qq):
    runner, home, source = routed
    (home / ".env").write_text("QQ_HOME_CHANNEL_NAME=old\nQQBOT_HOME_CHANNEL_THREAD_ID=stale\n", encoding="utf-8")
    await runner._hmwa_first_contact_notes(source("g", "group"), [], [])
    assert "QQ Bot" in runner._deliver_platform_notice.await_args.args[1]
    assert not runner._profile_configs["research"].get_home_channel(qq)
    runner._deliver_platform_notice.reset_mock()
    notes = []
    await asyncio.gather(*(runner._hmwa_first_contact_notes(source(chat), [], notes) for chat in ("a", "b")))
    target = runner._profile_configs["research"].get_home_channel(qq)
    assert target.chat_id in {"a", "b"}
    await runner._hmwa_first_contact_notes(source("later"), [], [])
    saved = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert saved["platforms"]["qqbot"]["home_channel"] == target.to_dict()
    assert saved["platforms"]["qqbot"]["home_channel"]["source"] == "auto_first_dm"
    assert HomeChannel.from_dict(target.to_dict()).source == "auto_first_dm"
    assert saved["onboarding"]["seen"]
    assert not (home / ".env").read_text(encoding="utf-8").strip()
    runner._deliver_platform_notice.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", ["QQ_HOME_CHANNEL=prior", "QQBOT_HOME_CHANNEL=prior", "yaml"])
async def test_dm_does_not_replace_existing_home_even_if_not_cached(routed, qq, saved):
    runner, home, source = routed
    if saved == "yaml":
        (home / "config.yaml").write_text(
            "platforms:\n  qqbot:\n    home_channel: {platform: qqbot, chat_id: prior}\n", encoding="utf-8")
    else:
        (home / ".env").write_text(saved + "\n", encoding="utf-8")
    await runner._hmwa_first_contact_notes(source("later"), [], [])
    config = (home / "config.yaml").read_text(encoding="utf-8")
    assert "later" not in config
    assert "prior" in (config if saved == "yaml" else (home / ".env").read_text(encoding="utf-8"))
    runner._deliver_platform_notice.assert_not_awaited()


def test_qq_home_alias_cleanup_does_not_restart_adapter_but_credential_change_does(qq, tmp_path):
    cfg = PlatformConfig(enabled=True)
    dotenv = tmp_path / ".env"

    def build(contents):
        dotenv.write_text(contents, encoding="utf-8")
        invalidate_env_file_cache(dotenv)
        return platform_build_print(qq, cfg, tmp_path)

    auth = "QQBOT_APP_ID=stub\n"
    initial = build(auth + "QQ_HOME_CHANNEL=old\nQQ_HOME_CHANNEL_THREAD_ID=old\nQQ_HOME_CHANNEL_NAME=old\n"
                    "QQBOT_HOME_CHANNEL=old\nQQBOT_HOME_CHANNEL_NAME=old\n")
    cleaned = build(auth)
    assert not plan_platform_changes({qq: cleaned}, {qq: initial}, {qq})
    changed = build("QQBOT_APP_ID=changed\n")
    assert plan_platform_changes({qq: changed}, {qq: cleaned}, {qq}).restart == (qq,)


@pytest.mark.parametrize("missing", [True, False])
def test_reconcile_clears_live_home_even_if_the_whole_platform_block_was_removed(qq, missing):
    live = PlatformConfig(enabled=True, home_channel=HomeChannel(qq, "old", "Old"))
    fresh = {} if missing else {qq: PlatformConfig(enabled=True, home_channel=None)}
    publish_runner_owned_settings({qq: live}, fresh)
    assert live.enabled and live.home_channel is None


@pytest.mark.parametrize("key", ["qqbot", "QqBoT"])
@pytest.mark.parametrize("target", ["null", "{platform: qqbot, chat_id: chosen}"])
def test_explicit_yaml_home_wins_over_stale_legacy_env(qq, tmp_path, monkeypatch, target, key):
    from gateway.config import load_gateway_config

    (tmp_path / "config.yaml").write_text(
        f"platforms:\n  {key}:\n    enabled: true\n    home_channel: {target}\n", encoding="utf-8")
    entry = platform_registry.get("qqbot")
    monkeypatch.setattr(entry, "env_enablement_fn", lambda: {"home_channel": {"chat_id": "stale"}})
    monkeypatch.setattr("gateway.config_env._configured_plugin_entries", lambda config: [entry])
    live = load_gateway_config(strict=True).get_home_channel(qq)
    assert (live.chat_id if live else None) == (None if target == "null" else "chosen")


@pytest.mark.asyncio
async def test_qq_reconcile_keeps_the_same_live_socket_through_set_and_clear(qq, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gateway.config import load_gateway_config

    path = tmp_path / "config.yaml"
    base = "gateway:\n  multiplex_profiles: false\nplatforms:\n  qqbot:\n    enabled: true\n"
    path.write_text(base, encoding="utf-8")
    (tmp_path / ".env").write_text("QQ_HOME_CHANNEL=previous\nQQ_HOME_CHANNEL_NAME=old\n", encoding="utf-8")
    runner = GatewayRunner(load_gateway_config())
    cfg = runner.config.platforms[qq]
    cfg.home_channel = HomeChannel(qq, "previous", "old")
    adapter = SimpleNamespace(config=cfg, disconnect=AsyncMock())
    runner.adapters[qq] = adapter
    runner._primary_build_prints = {qq: runner._primary_build_print(qq, cfg)}
    runner._running = True
    await runner._note_boot_platform_signature()
    monkeypatch.setattr(runner, "_recover_primary_plugins", lambda home: [])
    retire = AsyncMock()
    monkeypatch.setattr(runner, "_retire_primary_platform", retire)
    monkeypatch.setattr(runner, "_hot_start_primary_platforms", AsyncMock())
    (tmp_path / ".env").write_text("", encoding="utf-8")
    for target in ("new", None):
        suffix = "    home_channel: {platform: qqbot, chat_id: new}\n" if target else ""
        path.write_text(base + suffix, encoding="utf-8")
        receipt = await runner.reconcile_profile_platforms(None, reason="test")
        assert receipt["applied"] and not receipt["changed"]
        assert runner.adapters[qq] is adapter
        assert (cfg.home_channel.chat_id if cfg.home_channel else None) == target
        retire.assert_not_awaited()
        adapter.disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_owned_secondary_adapter_retains_socket_and_observes_rescans_and_sethome(routed, qq, monkeypatch):
    from types import SimpleNamespace

    runner, home, source = routed
    previous = PlatformConfig(enabled=True, home_channel=HomeChannel(qq, "old", "Old"))
    adapter = SimpleNamespace(config=previous, disconnect=AsyncMock())
    runner._profile_adapters = {"research": {qq: adapter}}
    fingerprint = platform_build_print(qq, previous, home)
    runner._profile_build_prints = {"research": {qq: fingerprint}}
    monkeypatch.setattr(runner, "_secondary_build_print", lambda *a: fingerprint)
    retire = AsyncMock()
    monkeypatch.setattr(runner, "_retire_secondary_platform", retire)
    for target in (None, HomeChannel(qq, "next", "Next"), None):
        fresh = GatewayConfig(platforms={qq: PlatformConfig(enabled=True, home_channel=target)})
        runner._profile_configs["research"] = fresh
        await runner._retire_stale_profile_platforms("research", home, fresh, {})
        retire.assert_not_awaited()
        assert adapter.config.home_channel == target
    msg = source("manual")
    msg._identity = RoutingIdentity("research", "research", home, home)
    await runner._handle_set_home_command(MessageEvent(text="/sethome", source=msg))
    assert runner._profile_configs["research"].get_home_channel(qq).chat_id == "manual"
    assert adapter.config.home_channel.chat_id == "manual"
    adapter.disconnect.assert_not_awaited()


def test_home_change_updates_delivery_but_preserves_active_prompt_until_next_conversation():
    from gateway.session import build_session_context

    runner = GatewayRunner.__new__(GatewayRunner)
    tg = Platform.TELEGRAM
    settings = PlatformConfig(enabled=True, token="bot-token")
    runner.config = GatewayConfig(platforms={tg: settings})
    msg = SessionSource(platform=tg, chat_id="101", user_id="111")

    def prompt(key, redact=False):
        return runner._pinned_session_context_prompt(build_session_context(msg, runner.config), redact, key)

    before = prompt("ongoing")
    chosen = HomeChannel(tg, "222", "selected-room", source="explicit")
    publish_runner_owned_settings({tg: settings}, {tg: PlatformConfig(home_channel=chosen)})
    assert runner.config.get_home_channel(tg) is chosen
    assert prompt("ongoing") is before
    after = prompt("new")
    assert "selected-room" in after
    publish_runner_owned_settings({tg: settings}, {})
    assert runner.config.get_home_channel(tg) is None
    assert prompt("new") is after
    assert "selected-room" not in prompt("fresh")
    assert "selected-room" not in prompt("new", redact=True)
    msg.chat_name = "renamed"
    assert "renamed" in prompt("ongoing")


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_selecting_home_does_not_write_an_enable_switch_for_a_live_bot(routed, qq, automatic):
    runner, home, source = routed
    msg = source("target")
    msg._identity = RoutingIdentity("research", "research", home, home)
    live = PlatformConfig(enabled=True)
    runner._profile_configs["research"].platforms[qq] = live
    if automatic:
        await runner._hmwa_first_contact_notes(msg, [], [])
    else:
        await runner._handle_set_home_command(MessageEvent(text="/sethome", source=msg))
    saved = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert set(saved["platforms"]["qqbot"]) == {"home_channel"}
    assert live.enabled and live.home_channel.chat_id == "target"
