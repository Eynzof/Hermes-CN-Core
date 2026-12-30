"""Live settings and dispatch on the standalone Desktop/TUI backend."""
from types import SimpleNamespace

import hermes_yaml
import pytest

from agent.swarm_mode import SwarmMode, SwarmTrigger
from agent.swarm_reminder import SwarmReminderProvider
from tui_gateway import server


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    launch, worker = tmp_path / "launch", tmp_path / "worker"
    launch.mkdir()
    worker.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setattr(server, "_hermes_home", launch)
    monkeypatch.setattr(server, "_profile_home", lambda name: worker if name == "worker" else None)
    monkeypatch.setattr(server, "_sessions", {
        "s": {"session_key": "s", "profile_home": str(worker), "cwd": str(tmp_path), "history": []},
        "other": {"session_key": "other", "cwd": str(tmp_path), "history": []},
    })
    events = []
    monkeypatch.setattr(server, "_emit", lambda *args: events.append(args))
    return server._sessions["s"], worker, events


def call(method, **params):
    return server._methods[method](1, params)


def attach(session):
    mode = SwarmMode()
    agent = SimpleNamespace(swarm_mode=mode, _init_swarm_mode=lambda: mode, model="model", provider="test",
                            session_id="s", tools=[], valid_tool_names={"delegate_task"})
    assert server._attach_built_agent("s", session, agent)
    return agent


def test_standalone_catalog_exposes_both_commands_and_the_alias(sessions):
    catalog = call("commands.catalog", session_id="s")["result"]
    commands = {"/swarm", "/zerg"}
    assert commands <= {key for key, desc in catalog["pairs"] if desc}
    assert commands <= {key for group in catalog["categories"] for key, desc in group["pairs"] if desc}
    assert catalog["canon"]["/sw"] == "/swarm"
    for key in (*commands, "/sw"):
        meta = catalog["commands"][key]
        assert meta["argument_mode"] == "mixed" and meta["slash_exec"] and meta["desktop"] is None


def test_global_is_the_owning_profiles_default_and_not_a_session_override(sessions):
    session, worker, _ = sessions
    assert call("config.get", key="swarm_mode")["result"]["value"] == "off"
    result = call("config.set", session_id="s", key="swarm", value="zerg", scope="global")["result"]
    assert result == {"key": "swarm_mode", "value": "zerg", "scope": "global"}
    assert hermes_yaml.safe_load((worker / "config.yaml").read_text())["swarm"]["default_mode"] == "zerg"
    assert call("config.get", key="swarm_mode", profile="worker")["result"]["value"] == "zerg"
    assert call("config.get", key="swarm_mode", session_id="other")["result"]["value"] == "off"
    assert server._lazy_info_route(session, {"model": "test"})["swarm_mode"] == "zerg"
    assert not (server._hermes_home / "config.yaml").exists()


def test_global_switch_refreshes_only_unpinned_sessions_in_its_profile(sessions):
    import threading

    session, _, events = sessions
    session.update(history_lock=threading.Lock(), attached_images=[])
    agent = attach(session)
    server._sessions["lazy"] = {"session_key": "lazy", "profile_home": session["profile_home"],
                                "cwd": session["cwd"], "history": []}
    events.clear()
    call("config.set", session_id="s", key="swarm", value="zerg", scope="global")
    assert agent.swarm_mode.level_name() == "zerg"
    assert {sid: info["swarm_mode"] for kind, sid, info in events if kind == "session.info"} == {
        "s": "zerg", "lazy": "zerg"}
    frame = server._compute_host_turn_frame("req", "s", session, "Next")
    assert frame["swarm_mode"] == "zerg" and not frame["swarm_task"]

    call("config.set", session_id="lazy", key="swarm", value="off")
    events.clear()
    call("config.set", profile="worker", key="swarm_mode", value="swarm", scope="global")
    assert agent.swarm_mode.level_name() == "swarm"
    assert call("config.get", key="swarm", session_id="lazy")["result"]["value"] == "off"
    assert [(sid, info["swarm_mode"]) for kind, sid, info in events if kind == "session.info"] == [("s", "swarm")]


def test_global_switch_during_lazy_build_respects_a_later_one_shot(sessions):
    session, _, events = sessions
    call("config.set", profile="worker", key="swarm", value="zerg", scope="global")
    agent = attach(session)
    assert agent.swarm_mode.level_name() == "zerg"
    call("slash.exec", session_id="s", command="/swarm Verify")
    call("config.set", session_id="s", key="swarm", value="off", scope="global")
    assert agent.swarm_mode.trigger is SwarmTrigger.TASK
    SwarmReminderProvider().on_turn_end(agent)
    assert events[-1][2]["swarm_mode"] == "off"


def test_wrong_profile_cannot_read_or_change_another_sessions_pin(sessions):
    session, worker, _ = sessions
    call("config.set", session_id="s", key="swarm_mode", value="zerg")
    selector = {"session_id": "s", "profile": "default"}
    assert call("config.get", key="swarm_mode", **selector)["result"]["value"] == "off"
    for scope in ("global", "session"):
        assert call("config.set", key="swarm_mode", value="off", scope=scope, **selector)["error"]["code"] == 4001
    assert call("slash.exec", command="/swarm off", **selector)["error"]["code"] == 4001
    assert session["swarm_mode"] == "zerg"
    assert not (worker / "config.yaml").exists() and not (server._hermes_home / "config.yaml").exists()


def test_switch_before_and_after_agent_build(sessions):
    session, worker, events = sessions
    for raw, expected in [(False, "off"), ("1", "swarm"), ("zerg", "zerg")]:
        result = call("config.set", session_id="s", key="swarm_mode", value=raw)["result"]
        assert result == {"key": "swarm_mode", "value": expected, "scope": "session"}
        assert call("config.get", session_id="s", key="swarm_mode")["result"]["value"] == expected
    assert server._fallback_session_info(session)["swarm_mode"] == "zerg"
    agent = attach(session)
    assert agent.swarm_mode.level_name() == "zerg" and not agent.swarm_mode.should_auto_exit
    call("config.set", session_id="s", key="swarm", value="on")
    assert agent.swarm_mode.level_name() == "swarm"
    assert events[-1][:2] == ("session.info", "s") and events[-1][2]["swarm_mode"] == "swarm"
    assert call("config.set", session_id="s", key="swarm", value="maybe")["error"]["code"] == 4002
    assert call("config.set", session_id="gone", key="swarm", value="on")["error"]["code"] == 4001
    assert call("config.set", key="swarm", value="on")["error"]["code"] == 4001
    assert not (worker / "config.yaml").exists()


@pytest.mark.parametrize("command, expected", [
    ("/swarm on", "swarm"), ("/swarm swarm", "swarm"), ("/swarm zerg", "zerg"),
    ("/zerg on", "zerg"), ("/swarm off", "off"), ("/zerg off", "off"), ("/sw on", "swarm"),
])
def test_manual_and_status(sessions, command, expected):
    session, _, _ = sessions
    agent = attach(session)
    for text in [command, "/swarm", "/zerg", "/swarm status", "/zerg status"]:
        result = call("slash.exec", session_id="s", command=text)["result"]
        assert result == {"type": "exec", "output": f"Swarm mode: {expected}"}
        assert agent.swarm_mode.level_name() == expected
        assert not agent.swarm_mode.should_auto_exit


def test_swarm_status_uses_the_session_language(sessions):
    _, worker, _ = sessions
    (worker / "config.yaml").write_text("display:\n  language: zh-CN\n")
    for command, label in [("/swarm on", "Swarm"), ("/zerg on", "Zerg"), ("/swarm status", "Zerg"),
                           ("/zerg off", "已关闭")]:
        result = call("slash.exec", session_id="s", command=command)["result"]
        assert result == {"type": "exec", "output": f"蜂群模式：{label}"}
    assert call("slash.exec", session_id="other", command="/swarm")["result"]["output"] == "Swarm mode: off"


@pytest.mark.parametrize("name", ["swarm", "zerg"])
def test_task_dispatch_across_deferred_build_then_refresh(sessions, name):
    session, _, events = sessions
    result = call("slash.exec", session_id="s", command=f"/{name} Check Foo.TS")["result"]
    assert result == {"type": "send", "message": "Check Foo.TS"}
    agent = attach(session)
    assert agent.swarm_mode.trigger == SwarmTrigger.TASK and agent.swarm_mode.level_name() == name
    SwarmReminderProvider().on_turn_end(agent)
    assert events[-1][2]["swarm_mode"] == "off"
    assert not agent.swarm_mode.is_active and session["swarm_mode"] == "off"
    assert call("config.get", session_id="other", key="swarm_mode")["result"]["value"] == "off"
    session["running"] = True
    assert call("slash.exec", session_id="s", command=f"/{name} Another")["error"]["code"] == 4009
    assert not agent.swarm_mode.is_active


@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("already_emitted", [True, False])
def test_isolated_turn_transfers_task_and_preserves_a_later_switch(sessions, monkeypatch, manual, already_emitted):
    import json
    import threading

    from tui_gateway.compute_host import ComputeHost

    parent, _, events = sessions
    parent.update(history_lock=threading.Lock(), attached_images=[], history_version=0)
    call("slash.exec", session_id="s", command="/swarm Check")
    assert events[-1][2]["swarm_mode"] == "swarm"
    frame = json.loads(json.dumps(server._compute_host_turn_frame("req", "s", parent, "Check")))
    with monkeypatch.context() as child:
        mirror = dict(session_key="s", history=[])
        child.setattr(server, "_sessions", {"s": mirror})
        agent = attach(mirror)
        ComputeHost._ensure_server_session(SimpleNamespace(_transport=None), server, frame)
        assert agent.swarm_mode.trigger is SwarmTrigger.TASK
        SwarmReminderProvider().on_turn_end(agent)
        assert mirror["swarm_mode"] == "off"
    parent["running"] = True
    if manual:
        call("config.set", session_id="s", key="swarm_mode", value="zerg")
    events.clear()
    child_info = {"swarm_mode": mirror["swarm_mode"], "model": "host-model"}
    server._on_compute_host_turn_done("req", "s", parent, {
        "type": "turn.end", "session_info_emitted": already_emitted, "session_info": child_info,
    })
    expected = "zerg" if manual else "off"
    assert parent["swarm_mode"] == expected
    assert not parent.get("swarm_task")
    assert parent["_metadata_mirror"]["swarm_mode"] == expected
    assert parent["_metadata_mirror"]["model"] == "host-model"
    assert child_info["swarm_mode"] == "off"
    levels = [info["swarm_mode"] for kind, sid, info in events if kind == "session.info" and sid == "s"]
    assert levels == ([expected] if manual or not already_emitted else [])
