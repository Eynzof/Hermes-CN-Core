"""Home selection via Desktop's native grant and the dashboard's messaging API."""

import json
from unittest.mock import Mock

import hermes_yaml as yaml
import pytest
from fastapi.testclient import TestClient

from gateway.config import Platform, load_gateway_config
from hermes_cli import gateway_platform_live
from hermes_cli.web_routers import messaging
from hermes_constants import get_hermes_home
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.hermes_cli.native_gateway_client import native_desktop_client

CHANNELS = "/api/messaging/channels"
HOME = "/api/messaging/home-channel"
WORK = "?profile=research"
SHARED = {"cron": True, "send_message": False, "notices": False}
UNREACHABLE = dict.fromkeys(SHARED, False)
TELEGRAM = {"enabled": True, "token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_1234"}


def _save(home, **config):
    (home / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _config(home):
    return yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))


def _session(home, profile, platform, chat, thread=None, *, transport=None):
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(
            f"sid-{chat}-{thread}", platform, session_key=f"agent:{profile}:{platform}:group:{chat}:{thread}",
            chat_id=chat, chat_type="group", display_name=f"Group {chat}", thread_id=thread,
            transport_profile=transport,
        ))


def _route(root, profile, chat, *, origin_profile=None):
    key = f"agent:{profile}:telegram:dm:{chat}"
    origin = {"platform": "telegram", "chat_id": chat, "chat_type": "dm", "chat_name": f"DM {chat}",
              "profile": origin_profile}
    with open_persistence(profile_scope(home=root)) as store:
        store.routing.upsert_routing_entry(
            key, json.dumps({"session_id": f"route-{chat}", "origin": origin}),
            routing_scope=str((root / "sessions").resolve()),
        )


def _row(client, platform="telegram", query=WORK):
    response = client.get(CHANNELS + query)
    assert response.status_code == 200, response.text
    return next(p for p in response.json()["platforms"] if p["platform"] == platform)


@pytest.fixture
def homes(_isolate_hermes_home, monkeypatch):
    root = get_hermes_home()
    work = root / "profiles" / "research"
    work.mkdir(parents=True)
    _save(root, gateway={"multiplex_profiles": True}, platforms={"telegram": TELEGRAM})
    _save(work)
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_HOME_CHANNEL", "GATEWAY_RELAY_URL"):
        monkeypatch.delenv(key, raising=False)
    return root, work


@pytest.fixture
def client(homes, monkeypatch):
    monkeypatch.setattr(gateway_platform_live, "reconcile_running_gateway_platforms", Mock(return_value=None))
    return native_desktop_client(monkeypatch, {"research": homes[1]})


def test_native_ticket_and_session_ownership_bound_both_reads_and_writes(client, homes):
    root, work = homes
    _save(work, platforms={"telegram": TELEGRAM})
    _session(work, "research", "telegram", "101", "5")
    _session(root, "main", "telegram", "private")
    _route(root, "research", "202")
    _route(root, "other", "foreign")
    _route(root, "research", "mismatch", origin_profile="other")
    _route(root, "main", "launch")
    result = _row(client)
    assert {(c["chat_id"], c["thread_id"], c["name"]) for c in result["candidates"]} == {
        ("101", "5", "Group 101"), ("202", None, "DM 202")}
    assert {c["chat_id"] for c in _row(client, query="")["candidates"]} == {"private", "launch"}
    assert TELEGRAM["token"] not in client.get(CHANNELS + WORK).text
    original = _config(work)
    for target in ({"chat_id": "private"}, {"chat_id": "101"}, {"chat_id": "101", "thread_id": "99"}):
        response = client.put(HOME + WORK, json={"platform": "telegram", **target})
        assert response.status_code == 403 and response.json()["detail"]["code"] == "unknown_channel"
    assert _config(work) == original
    result = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "101", "thread_id": "5"})
    assert result.status_code == 200, result.text
    assert result.json()["reachability"]["send_message"] is True
    assert result.json()["hot_served"] is False
    assert _config(work)["platforms"]["telegram"]["home_channel"]["name"] == "Group 101"
    assert "home_channel" not in _config(root)["platforms"]["telegram"]


def test_requires_grant_and_profile_in_url_and_strict_wire_values(client, homes):
    from hermes_cli.web_server import app

    assert TestClient(app).get(CHANNELS).status_code in (401, 403)
    assert client.get(CHANNELS + "?profile=missing").status_code == 403
    assert client.get(CHANNELS + WORK + "&profile=default").status_code == 403
    body = {"platform": "telegram", "chat_id": "123"}
    assert client.put(HOME, json={**body, "profile": "research"}).status_code == 403
    for change in ({"profile": "research"}, {"user_id": "a"}, {"chat_id": ""}, {"chat_id": 123},
                   {"platform": "../bad"}, {"thread_id": "a\nb"}, {"name": "x" * 300}):
        assert client.put(HOME + WORK, json={**body, **change}).status_code == 422
    assert client.delete(HOME + WORK + "&platform=local").status_code == 400
    assert client.delete(HOME + WORK + "&platform=unknown").status_code == 400
    assert client.request("DELETE", HOME + WORK + "&platform=telegram",
                          json={"profile": "research"}).status_code in (400, 422)
    assert _config(homes[1]) == {}


def _primary_routes(root):
    _save(root, platforms={"telegram": TELEGRAM}, gateway={"multiplex_profiles": True, "profile_routes": [
        {"platform": "telegram", "chat_id": "100", "profile": "research"},
        {"platform": "telegram", "chat_id": "100", "thread_id": "7", "profile": "other"},
        {"platform": "telegram", "chat_id": "300", "profile": "research", "enabled": False},
        {"platform": "telegram", "chat_id": "400", "profile": "research", "bot_profile": "other"},
        {"platform": "telegram", "chat_id": "500", "profile": "research"},
    ]})


@pytest.mark.parametrize("another_bot", [False, True])
def test_shared_cron_uses_dispatch_winner_and_per_platform_ownership(client, homes, another_bot):
    root, work = homes
    _primary_routes(root)
    if another_bot:
        _save(work, platforms={"discord": {"enabled": True, "token": "discord-owned"}})
    for chat, thread in (("100", "7"), ("100", "8"), ("300", None), ("400", None)):
        _session(work, "research", "telegram", chat, thread, transport="default")
    candidates = {(item["chat_id"], item["thread_id"]): item for item in _row(client)["candidates"]}
    assert candidates["500", None]["reachability"] == SHARED
    assert candidates["100", "8"]["reachability"] == SHARED
    for chat, thread in (("100", "7"), ("300", None), ("400", None)):
        response = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": chat, "thread_id": thread})
        assert response.status_code in (403, 409)
    assert "telegram" not in _config(work).get("platforms", {})
    response = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "100", "thread_id": "8"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["profile"] == "research" and result["reachability"] == SHARED
    assert result["reasons"]["send_message"] == ("other_bot_owned" if another_bot else "shared_bot")
    assert result["reasons"]["notices"] == "shared_bot"
    assert _row(client)["reachability"] == SHARED
    saved = _config(work)["platforms"]["telegram"]
    assert set(saved) == {"home_channel"}
    assert saved["home_channel"]["source"] == "explicit"
    assert not (work / ".env").exists()
    _save(root, platforms={"telegram": TELEGRAM})
    assert _row(client)["reachability"] == UNREACHABLE
    assert client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "100", "thread_id": "8"}).status_code == 409
    assert client.delete(HOME + WORK + "&platform=telegram").status_code == 200


def test_no_borrowing_when_primary_is_unconfigured_or_profile_owns_the_same_platform(client, homes):
    root, work = homes
    _primary_routes(root)
    _session(work, "research", "telegram", "100", transport="default")
    _save(work, platforms={"telegram": TELEGRAM})
    body = {"platform": "telegram", "chat_id": "100"}
    assert client.put(HOME + WORK, json=body).status_code in (403, 409)
    _save(work)
    _save(root, gateway=_config(root)["gateway"])
    response = client.put(HOME + WORK, json=body)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "channel_unreachable"
    assert _config(work) == {}


def test_legacy_qq_aliases_removed_and_null_masks_stale_env_on_live_clear(client, homes, monkeypatch):
    from gateway.config import HomeChannel, PlatformConfig
    from gateway.platform_registry import PlatformEntry, platform_registry
    from gateway.run_platform_reconcile import publish_runner_owned_settings

    root, work = homes
    platform_registry.register(PlatformEntry(
        name="qqbot", label="QQ Bot", adapter_factory=lambda cfg: None, check_fn=lambda: True, source="plugin",
        cron_deliver_env_var="QQBOT_HOME_CHANNEL", is_connected=lambda cfg: bool(cfg.token)))
    try:
        qq = Platform("qqbot")
        old = HomeChannel(qq, "old", "Old")
        live = PlatformConfig(enabled=True, token="owned", home_channel=old)
        _save(work, platforms={"qqbot": live.to_dict()}, gateway={"qqbot": {"home_channel": old.to_dict()}})
        _session(work, "research", "qqbot", "new")
        keep = "OTHER=untouched\nWEIXIN_HOME_CHANNEL=other\n"
        aliases = "".join(f"export {prefix}_HOME_CHANNEL{suffix} = old\n"
                          for prefix in ("QQ", "QQBOT") for suffix in ("", "_NAME", "_THREAD_ID"))
        (root / ".env").write_text(aliases, encoding="utf-8")

        def reconcile(profile, home):
            assert (profile, home) == ("research", work)
            from hermes_cli.web_server_profiles import _profile_scope
            with _profile_scope(profile):
                publish_runner_owned_settings({qq: live}, load_gateway_config(strict=True).platforms)
            return {"applied": True, "platforms": {"qqbot": "connected"}}

        apply = Mock(side_effect=reconcile)
        monkeypatch.setattr(gateway_platform_live, "reconcile_running_gateway_platforms", apply)
        for save in (True, False):
            (work / ".env").write_text(keep + aliases, encoding="utf-8")
            response = (client.put(HOME + WORK, json={"platform": "qqbot", "chat_id": "new", "name": "团队"})
                        if save else client.delete(HOME + WORK + "&platform=qqbot"))
            assert response.status_code == 200, response.text
            assert response.json()["hot_served"] is True
            assert (work / ".env").read_text(encoding="utf-8") == keep
            assert (root / ".env").read_text(encoding="utf-8") == aliases
            row = _row(client, "qqbot")
            assert row["name"] == "QQ Bot"
            assert row["home_channel"] == response.json()["home_channel"]
            assert "home_channel" not in _config(work)["gateway"]["qqbot"]
            if save:
                assert live.home_channel.chat_id == "new"
                assert row["home_channel"] == {
                    "chat_id": "new", "name": "团队", "thread_id": None, "source": "explicit"}
            else:
                assert live.home_channel is row["home_channel"] is None
                assert _config(work)["platforms"]["qqbot"]["home_channel"] is None
                assert row["reachability"] == UNREACHABLE
        assert apply.call_count == 2
    finally:
        platform_registry.unregister("qqbot")


def test_legacy_home_read_without_migration_and_canonical_plugin_labels(client, homes):
    root, work = homes
    (work / ".env").write_text("QQ_HOME_CHANNEL=old\nQQ_HOME_CHANNEL_NAME=遗留\n", encoding="utf-8")
    entries = client.get(CHANNELS + WORK)
    assert entries.status_code == 200, entries.text
    rows = {row["platform"]: row for row in entries.json()["platforms"]}
    assert {"qqbot", "weixin", "wecom", "dingtalk", "feishu", "telegram"} <= rows.keys()
    assert rows["qqbot"]["name"] == "QQ Bot"
    assert rows["qqbot"]["home_channel"] == {"chat_id": "old", "name": "遗留", "thread_id": None, "source": "explicit"}
    assert rows["telegram"]["home_channel"] is None
    assert rows["telegram"]["reachability"] == UNREACHABLE
    assert _config(work) == {} and not (root / "state.db").exists() and not (work / "state.db").exists()


@pytest.mark.parametrize("key", ["config.yaml", ".env", "state.db", "sessions"])
def test_redirected_profile_state_refused(client, homes, key):
    root, work = homes
    (work / key).unlink(missing_ok=True)
    (work / key).symlink_to(root / key)
    assert client.get(CHANNELS + WORK).status_code in (400, 403)
    assert client.delete(HOME + WORK + "&platform=telegram").status_code in (400, 403)
    assert _config(root)["platforms"]["telegram"] == TELEGRAM


@pytest.mark.parametrize("state,running,scoped,writer,expected", [
    ("connected", True, False, 123, "connected"),
    ("connected", True, False, None, "connected"),
    ("connected", True, False, 456, "disabled"),
    ("connected", False, False, 123, "disabled"),
    ("connected", True, True, 123, "disabled"),
    ("retrying", True, False, 123, "retrying"),
    ("connecting", True, False, 123, "connecting"),
    ("error", True, False, 123, "error"),
    ("disabled", True, False, 123, "disabled"),
    ("stopped", True, False, 123, "disabled"),
])
def test_feishu_diagnosis_uses_only_current_live_unscoped_writer(
    homes, monkeypatch, state, running, scoped, writer, expected
):
    """Desktop #471: plugin may be online before the dashboard loads its credentials."""
    from gateway.status import GatewayLiveness
    from hermes_cli.web_server_messaging import _build_catalog_entry

    monkeypatch.setattr(messaging, "resolve_gateway_liveness", lambda **kw: GatewayLiveness(running, 123, "pid"))
    monkeypatch.setattr(messaging, "_platform_enablement", lambda *a: (False, False, None))
    record = {"state": state}
    if writer is not None:
        record.update(writer_pid=writer, writer_start_time=1)
    runtime = {"pid": 123, "start_time": 1, "platforms": {"feishu": record}}
    payload = messaging._messaging_platform_payload(_build_catalog_entry("feishu"), {}, runtime, scoped=scoped)
    assert payload["state"] == expected
    if expected == "connected":
        assert payload["enabled"] and payload["configured"]
    elif expected == "disabled":
        assert not payload["enabled"]


def test_online_feishu_visible_even_before_dashboard_catalog_loads_plugin(homes, monkeypatch):
    from gateway.status import GatewayLiveness
    from hermes_cli import web_server

    monkeypatch.setattr(messaging, "_messaging_platform_catalog", lambda: ())
    monkeypatch.setattr(messaging, "available_catalog_platforms", lambda: ())
    monkeypatch.setattr(messaging, "resolve_gateway_liveness", lambda **kw: GatewayLiveness(True, 123, "pid"))
    monkeypatch.setattr(messaging, "read_runtime_status", lambda: {
        "pid": 123, "platforms": {"feishu": {"state": "connected"}, "other:qqbot": {"state": "connected"}},
    })
    client = TestClient(web_server.app, headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN})
    rows = client.get("/api/messaging/platforms").json()["platforms"]
    assert [(p["id"], p["state"], p["enabled"], p["configured"]) for p in rows] == [
        ("feishu", "connected", True, True)]


@pytest.mark.parametrize("off", [False, "false", 0])
def test_explicitly_disabled_platform_keeps_disabled_during_old_retry(homes, monkeypatch, off):
    from gateway.status import GatewayLiveness
    from hermes_cli.web_server_messaging import _build_catalog_entry

    _save(homes[0], platforms={"telegram": {"enabled": off}})
    monkeypatch.setattr(messaging, "resolve_gateway_liveness", lambda **kw: GatewayLiveness(True, 123, "pid"))
    runtime = {"pid": 123, "platforms": {"telegram": {"state": "retrying"}}}
    row = messaging._messaging_platform_payload(_build_catalog_entry("telegram"), {}, runtime)
    assert row["state"] == "disabled" and not row["enabled"]


def test_native_live_runner_respects_dropped_adapter_boundary_and_route_changes(client, homes, monkeypatch):
    from gateway.run import GatewayRunner
    from hermes_cli.web_server import app

    root, work = homes
    _primary_routes(root)
    _session(work, "research", "telegram", "100")
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.__dict__.update(vars(app.state.gateway_runner))
    runner.config = load_gateway_config()
    runner._primary_profile_name = "default"
    runner._profile_bot_platforms = {"research": set()}
    runner.adapters = {Platform.TELEGRAM: object()}
    runner._profile_adapters = {"research": {}}
    monkeypatch.setattr(app.state, "gateway_runner", runner)
    body = {"platform": "telegram", "chat_id": "100"}
    response = client.put(HOME + WORK, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["reachability"] == SHARED
    runner._profile_bot_platforms["research"].add(Platform.DISCORD)
    assert _row(client)["reachability"] == SHARED
    assert _row(client)["reasons"]["send_message"] == "other_bot_owned"
    runner.adapters.clear()
    assert _row(client)["reachability"] == UNREACHABLE
    runner.adapters[Platform.TELEGRAM] = object()
    runner._profile_bot_platforms["research"].add(Platform.TELEGRAM)
    assert _row(client)["reachability"] == UNREACHABLE
    assert client.put(HOME + WORK, json=body).status_code == 409


def test_primary_cannot_claim_chat_dispatched_to_a_satellite(client, homes):
    root, _ = homes
    _primary_routes(root)
    _session(root, "main", "telegram", "100")
    assert client.put(HOME + "?profile=default", json={
        "platform": "telegram", "chat_id": "100",
    }).status_code in (403, 409)
    assert "home_channel" not in _config(root)["platforms"]["telegram"]


def test_automatic_home_reads_back_and_manual_replacement_does_not_promote_secrets(client, homes, monkeypatch):
    from gateway.status import GatewayLiveness

    _, work = homes
    _save(work, platforms={"telegram": {**TELEGRAM, "home_channel": {
        "platform": "telegram", "chat_id": "old", "name": "Old", "source": "auto_first_dm"}}})
    _session(work, "research", "telegram", "200")
    assert _row(client)["home_channel"]["source"] == "auto_first_dm"
    monkeypatch.setattr("gateway.status.resolve_gateway_liveness", lambda **kw: GatewayLiveness(True, 101, "pid"))
    (work / "gateway_state.json").write_text(json.dumps({
        "pid": 101, "platforms": {"telegram": {"state": "connected", "writer_pid": 101}},
    }), encoding="utf-8")
    value = {"platform": "telegram", "chat_id": "200"}
    assert client.put(HOME + WORK, json={**value, "name": "${TELEGRAM_BOT_TOKEN}"}).status_code == 422
    result = client.put(HOME + WORK, json=value)
    assert result.status_code == 200, result.text
    assert result.json()["reachability"] == dict.fromkeys(SHARED, True)
    assert _row(client)["home_channel"]["source"] == "explicit"


@pytest.mark.asyncio
async def test_http_to_gateway_control_set_and_clear_preserve_adapter(homes, monkeypatch):
    """The real control socket round trip, with only the IM network transport replaced."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.control_socket import GatewayControlServer
    from gateway.run import GatewayRunner
    from gateway.run_platform_reconcile import reconcile_platforms_verb
    from hermes_cli import web_server

    root, _ = homes
    _session(root, "main", "telegram", "888")
    (root / ".env").write_text("TELEGRAM_HOME_CHANNEL=old\nTELEGRAM_HOME_CHANNEL_THREAD_ID=legacy\n", encoding="utf-8")
    tg = Platform.TELEGRAM
    runner = GatewayRunner(load_gateway_config())
    settings = runner.config.platforms[tg]
    adapter = SimpleNamespace(config=settings, disconnect=AsyncMock())
    runner.adapters[tg] = adapter
    runner._primary_build_prints = {tg: runner._primary_build_print(tg, settings)}
    runner._running = True
    await runner._note_boot_platform_signature()
    monkeypatch.setattr(runner, "_recover_primary_plugins", lambda home: [])
    monkeypatch.setattr(runner, "_retire_primary_platform", AsyncMock())
    monkeypatch.setattr(runner, "_hot_start_primary_platforms", AsyncMock())
    monkeypatch.setattr(web_server.app.state, "gateway_runner", runner, raising=False)
    server = GatewayControlServer(root, verb_handlers={
        "reconcile-platforms": reconcile_platforms_verb(runner, asyncio.get_running_loop())})
    assert await server.start()
    try:
        http = TestClient(web_server.app, headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN})
        chosen = await asyncio.to_thread(http.put, HOME + "?profile=default",
                                         json={"platform": "telegram", "chat_id": "888"})
        assert chosen.status_code == 200 and chosen.json()["hot_served"], chosen.text
        assert runner.delivery_router.config.get_home_channel(tg).chat_id == "888"
        assert runner.adapters[tg] is adapter
        cleared = await asyncio.to_thread(http.delete, HOME + "?profile=default&platform=telegram")
        assert cleared.status_code == 200 and cleared.json()["hot_served"], cleared.text
        assert runner.delivery_router.config.get_home_channel(tg) is None
        assert runner.adapters[tg] is adapter and adapter.config.home_channel is None
        runner._retire_primary_platform.assert_not_awaited()
        runner._hot_start_primary_platforms.assert_not_awaited()
        adapter.disconnect.assert_not_awaited()
    finally:
        await server.stop()


def test_saved_chat_label_is_literal_even_if_an_im_user_named_it_like_an_env_reference(client, homes):
    _, work = homes
    _save(work, platforms={"telegram": TELEGRAM})
    (work / ".env").write_text("PRIVATE_LABEL=never-returned\n", encoding="utf-8")
    with open_persistence(profile_scope(home=work)) as store:
        store.sessions.create(NewSession(
            "template-name", "telegram", session_key="agent:research:telegram:dm:42",
            chat_id="42", display_name="${PRIVATE_LABEL}"))
    response = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "42"})
    assert response.status_code == 200, response.text
    assert "never-returned" not in client.get(CHANNELS + WORK).text
    assert response.json()["home_channel"] == _row(client)["home_channel"]


def test_history_on_a_named_bot_does_not_authorize_a_chat_since_routed_elsewhere(client, homes):
    root, work = homes
    _save(work, platforms={"telegram": TELEGRAM})
    _session(work, "research", "telegram", "777", transport="research")
    _save(root, gateway={"multiplex_profiles": True, "profile_routes": [
        {"platform": "telegram", "bot_profile": "research", "chat_id": "777", "profile": "other"},
    ]})
    body = {"platform": "telegram", "chat_id": "777"}
    response = client.put(HOME + WORK, json=body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reasons"]["cron"] == "different_profile"
    assert "home_channel" not in _config(work)["platforms"]["telegram"]
    assert _row(client)["candidates"][0]["reachability"] == UNREACHABLE


def test_channel_page_caps_each_platform_and_can_select_an_older_chat(client, homes):
    root, work = homes
    _save(work, platforms={"telegram": TELEGRAM})
    with open_persistence(profile_scope(home=work)) as store:
        for index in range(250):
            store.sessions.create(NewSession(
                f"tg-{index}", "telegram", session_key=f"agent:research:telegram:dm:{index}",
                chat_id=str(index), display_name=f"DM {index}", system_prompt="large" * 2000,
            ))
    _session(work, "research", "discord", "other")
    _route(root, "research", "route-only")
    response = client.get(CHANNELS + WORK)
    assert response.status_code == 200, response.text
    rows = {r["platform"]: r for r in response.json()["platforms"]}
    assert len(rows["telegram"]["candidates"]) == 100
    assert rows["discord"]["candidates"][0]["chat_id"] == "other"
    assert "0" not in {c["chat_id"] for c in rows["telegram"]["candidates"]}
    limited = client.get(CHANNELS + WORK + "&platform=telegram&limit=3").json()["platforms"]
    assert len(limited) == 1 and limited[0]["platform"] == "telegram"
    assert len(limited[0]["candidates"]) == 3
    for query in ("&limit=0", "&limit=101", "&platform=../bad"):
        assert client.get(CHANNELS + WORK + query).status_code == 422
    assert client.get(CHANNELS + WORK + "&platform=local").status_code == 400
    response = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "0"})
    assert response.status_code == 200, response.text
    assert response.json()["home_channel"]["name"] == "DM 0"
    assert _row(client)["home_channel"]["chat_id"] == "0"


@pytest.mark.parametrize("thread", [None, "42"])
def test_active_shared_route_supersedes_a_retired_bot_but_keeps_the_label(client, homes, thread):
    root, work = homes
    _primary_routes(root)
    _session(work, "research", "telegram", "500", thread, transport="oldbot")
    candidate, = [c for c in _row(client)["candidates"] if (c["chat_id"], c["thread_id"]) == ("500", thread)]
    assert candidate["name"] == "Group 500" and candidate["reachability"] == SHARED
    response = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "500", "thread_id": thread})
    assert response.status_code == 200, response.text
    assert response.json()["reachability"] == SHARED
    assert response.json()["home_channel"]["name"] == "Group 500"
    _save(root, platforms={"telegram": TELEGRAM}, gateway={"multiplex_profiles": True})
    assert _row(client)["reachability"] == UNREACHABLE


@pytest.mark.parametrize("cohosted", [True, False])
def test_sessions_only_keeps_profile_preflight_without_live_notices(client, homes, monkeypatch, cohosted):
    from gateway import run_sessions_only
    from gateway.run import GatewayRunner
    from hermes_cli.web_routers import home_channels
    from hermes_cli.web_server import app

    root, work = homes
    _primary_routes(root)
    _session(root, "main", "telegram", "900")
    if cohosted:
        runner = GatewayRunner.__new__(GatewayRunner)
        runner.__dict__.update(vars(app.state.gateway_runner))
        runner._sessions_only = True
        runner.config = load_gateway_config()
        runner._primary_profile_name = "default"
        runner._profile_bot_platforms = {"research": set()}
        runner.adapters = {}
        runner._profile_adapters = {"research": {}}
        monkeypatch.setattr(app.state, "gateway_runner", runner)
    else:
        monkeypatch.setattr(run_sessions_only, "owner_is_sessions_only", lambda home: home == root)
        monkeypatch.setattr(home_channels, "_connected", lambda home: (set(), True))
        monkeypatch.setattr("hermes_cli.gateway_multiplex_served.recorded_served_profiles", lambda home: ["default"])
    result = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "500"})
    assert result.status_code == 200, result.text
    assert result.json()["reachability"] == _row(client)["reachability"] == SHARED
    assert set(_config(work)["platforms"]["telegram"]) == {"home_channel"}
    direct = client.put(HOME + "?profile=default", json={"platform": "telegram", "chat_id": "900"})
    assert direct.status_code == 200, direct.text
    assert direct.json()["reachability"] == {"cron": True, "send_message": True, "notices": False}


@pytest.mark.parametrize("rule,field", [("guild_id", "scope_id"), ("user_id", "user_id")])
def test_home_outside_candidates_keeps_private_routing_identity(client, homes, rule, field):
    root, _ = homes
    target = {"platform": "discord", "chat_id": "123", "name": "saved", field: "private-identity"}
    _save(root, platforms={"discord": {"enabled": True, "token": "owned", "home_channel": target}},
          gateway={"multiplex_profiles": True, "profile_routes": [
              {"platform": "discord", "profile": "research", rule: "private-identity", "chat_id": "123"}]})
    row = _row(client, "discord", query="?profile=default")
    assert row["candidates"] == []
    assert row["reachability"] == UNREACHABLE
    assert row["reasons"]["cron"] == "different_profile"
    assert "private-identity" not in json.dumps(row)
    assert set(row["home_channel"]) == {"chat_id", "name", "source", "thread_id"}


def test_emoji_label_round_trips_without_allowing_controls_or_invisible_ids(client, homes):
    from pydantic import ValidationError
    from hermes_cli.web_routers.home_channels import HomeSelection

    _, work = homes
    _save(work, platforms={"telegram": TELEGRAM})
    _session(work, "research", "telegram", "42")
    body = {"platform": "telegram", "chat_id": "42", "name": "研发团队🧑‍💻"}
    response = client.put(HOME + WORK, json=body)
    assert response.status_code == 200, response.text
    assert _row(client)["home_channel"]["name"] == body["name"]
    for key, bad in (("name", "bad\u202eabc"), ("name", "a\u2067b"), ("name", "a\x00b"),
                     ("chat_id", "1\u200d2"), ("thread_id", "1\u200d2")):
        assert client.put(HOME + WORK, json={**body, key: bad}).status_code == 422
    with pytest.raises(ValidationError):
        HomeSelection(**{**body, "name": "broken\ud800"})


def test_legacy_read_and_clear_use_the_same_transport_home_alias(client, homes, monkeypatch):
    from gateway import run

    _, work = homes
    key = "MOVED_BOT_DESTINATION"
    monkeypatch.setattr(run, "_home_target_env_var", lambda name: key if name == "feishu" else name.upper() + "_HOME_CHANNEL")
    (work / ".env").write_text(f"{key}=route-id\n{key}_NAME=Team\n{key}_THREAD_ID=t\nKEEP=1\n", encoding="utf-8")
    assert _row(client, "feishu")["home_channel"] == {
        "chat_id": "route-id", "name": "Team", "thread_id": "t", "source": "explicit"}
    assert client.delete(HOME + WORK + "&platform=feishu").status_code == 200
    assert (work / ".env").read_text(encoding="utf-8") == "KEEP=1\n"


def test_offline_multiplex_opt_out_disallows_borrowing_even_with_exact_route(client, homes):
    root, work = homes
    _primary_routes(root)
    config = _config(root)
    config["gateway"]["multiplex_profiles"] = False
    _save(root, **config)
    _session(work, "research", "telegram", "500", transport="default")
    selected = next(c for c in _row(client)["candidates"] if c["chat_id"] == "500")
    assert selected["reachability"] == UNREACHABLE
    assert client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "500"}).status_code == 409
    assert _config(work) == {}


def test_put_checks_the_exact_topic_even_past_the_browse_limit(client, homes):
    _, work = homes
    _save(work, platforms={"telegram": TELEGRAM})
    with open_persistence(profile_scope(home=work)) as store:
        for index in range(101):
            store.sessions.create(NewSession(
                f"topic-{index}", "telegram", session_key=f"agent:research:telegram:group:-1:{index}",
                chat_id="-1", thread_id=str(index), display_name=f"Topic {index}",
            ))
    response = client.put(HOME + WORK, json={"platform": "telegram", "chat_id": "-1", "thread_id": "0"})
    assert response.status_code == 200, response.text
    assert response.json()["home_channel"]["name"] == "Topic 0"
