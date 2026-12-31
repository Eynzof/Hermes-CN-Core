"""Cold dashboard requests and live config changes on the same running app."""

import asyncio
import json
import os
import sys
import threading
from types import SimpleNamespace

import httpx
import pytest

from hermes_cli import plugins, web_server, web_server_dashboard as dashboard
from hermes_constants import get_hermes_home
from tests.hermes_cli.test_plugin_api_consent_gate import _install, _plugins


@pytest.fixture
def launch(monkeypatch, tmp_path):
    home = get_hermes_home()
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", lambda: tmp_path / "empty-bundled")
    monkeypatch.setattr(plugins.PluginManager, "_scan_entry_points", lambda self: [])
    monkeypatch.setattr(web_server, "_dashboard_plugins_cache", None)
    monkeypatch.setattr(web_server.app.router, "routes", list(web_server.app.router.routes))
    modules = set(sys.modules)
    yield home
    for manager in plugins._known_plugin_managers():
        manager.unload()
        if host := manager._running_plugin_host():
            host.shutdown()
    for name in set(sys.modules) - modules:
        if name.startswith("hermes_dashboard_plugin_"):
            del sys.modules[name]


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web_server.app), base_url="http://testserver",
        headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN},
    )


def _unexpected_scan(*args, **kwargs):
    pytest.fail("unexpected dashboard plugin rescan")


@pytest.mark.asyncio
async def test_concurrent_cold_mount_replays_each_request_once(launch, monkeypatch):
    _install(launch, "coldprobe")
    _plugins(launch, enabled=["coldprobe"])
    mount, ready = dashboard._try_hot_mount_plugin_api, threading.Barrier(3, timeout=10)

    def together(name):
        # All three must have missed the original route table before any one installs the router.
        ready.wait()
        return mount(name)

    async with _client() as client:
        with monkeypatch.context() as patch:
            patch.setattr(dashboard, "_try_hot_mount_plugin_api", together)
            replies = await asyncio.gather(*(client.get("/api/plugins/coldprobe/ping") for _ in range(3)))
        assert [r.status_code for r in replies] == [200, 200, 200]
        assert all(r.json() == {"pong": True} for r in replies)

        monkeypatch.setattr(web_server, "_discover_dashboard_plugins", _unexpected_scan)
        missing = await client.get("/api/plugins/coldprobe/missing")
        assert (missing.status_code, missing.json()) == (404, {"detail": "Not Found"})


_REGISTER = '''
import os
from pathlib import Path

def register(ctx):
    global runtime
    runtime = ctx
    ctx.register_auxiliary_task("probe_task", display_name="Probe", description="Probe task",
                                defaults={"allow_main_fallback": False})
    Path(__file__).with_name("registered").write_text(str(os.getpid()), encoding="utf-8")
    ctx.on_unload(unload)

def unload():
    global runtime
    runtime = None
    Path(__file__).with_name("unloaded").touch()
'''

_API = '''
import os
import sys
from pathlib import Path
from fastapi import APIRouter

name = Path(__file__).parents[1].name
plugin = sys.modules.get("hermes_plugins." + name)
with Path(__file__).with_name("imports").open("a", encoding="utf-8") as stream:
    print(os.getpid(), file=stream)
router = APIRouter()

@router.get("/ping")
def ping():
    ctx = getattr(plugin, "runtime", None)
    answer = None
    if ctx is not None:
        answer = ctx.llm.complete([{"role": "user", "content": "hi"}], task="probe_task").text
    return {"pid": os.getpid(), "answer": answer}
'''


def _install_task_plugin(home, name):
    folder = home / "plugins" / name
    api = folder / "dashboard"
    api.mkdir(parents=True)
    (folder / "plugin.yaml").write_text(json.dumps({"name": name, "version": "1.0"}), encoding="utf-8")
    (folder / "__init__.py").write_text(_REGISTER, encoding="utf-8")
    (api / "manifest.json").write_text(json.dumps({"name": name, "api": "api.py"}), encoding="utf-8")
    (api / "api.py").write_text(_API, encoding="utf-8")
    return folder


async def _tasks(client, params):
    response = await client.get("/api/model/auxiliary", params=params)
    assert response.status_code == 200, response.text
    return {row["task"]: row for row in response.json()["tasks"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(("profile", "isolation"), [
    (None, "host"), ("beta", "host"), ("beta", "in_process"), (None, "in_process"),
])
async def test_config_reload_binds_api_and_task_to_owning_profile(launch, monkeypatch, profile, isolation):
    beta = launch / "profiles" / "beta"
    beta.mkdir(parents=True)
    for home in (launch, beta):
        _plugins(home, isolation=isolation)
    home = beta if profile else launch
    params, other = ({"profile": "beta"}, {}) if profile else ({}, {"profile": "beta"})
    name = f"{profile or 'launch'}probe_{isolation}"
    folder = _install_task_plugin(home, name)

    def complete(*, task, **kwargs):
        assert task == "probe_task"
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=str(get_hermes_home())))])

    monkeypatch.setattr("agent.auxiliary_client.call_llm", complete)
    path = f"/api/plugins/{name}/ping"
    async with _client() as client:
        async def save(**selection):
            reply = await client.put("/api/config", params=params, json={"config": {"plugins": selection}})
            assert reply.json() == {"ok": True}

        assert "probe_task" not in await _tasks(client, params)
        assert (await client.get(path, params=params)).status_code == 404
        await save(enabled=[name, "other"])
        responses = await asyncio.gather(*(client.get(path, params=params) for _ in range(3)))
        tasks = await _tasks(client, params)
        assert [r.status_code for r in responses] == [200, 200, 200]
        assert "probe_task" in tasks, [r.json() for r in responses]
        assert [r.json()["answer"] for r in responses] == [str(home)] * 3
        pid = int((folder / "registered").read_text(encoding="utf-8"))
        hosted = profile is not None or isolation == "host"
        assert (pid != os.getpid()) == hosted
        assert {r.json()["pid"] for r in responses} == {pid}
        assert (folder / "dashboard" / "imports").read_text(encoding="utf-8").splitlines() == [str(pid)]
        with monkeypatch.context() as patch:
            patch.setattr(web_server, "_discover_dashboard_plugins", _unexpected_scan)
            patch.setattr(dashboard, "_discover_dashboard_plugins", _unexpected_scan)
            assert (await client.get(f"/api/plugins/{name}/missing", params=params)).status_code == 404
        task = tasks["probe_task"]
        assert task["plugin"] == name and task["allow_main_fallback"] is False
        assert "probe_task" not in await _tasks(client, other)
        assert (await client.get(path, params=other)).status_code == 404

        await save(enabled=["other", name, name], disabled=[])
        assert not (folder / "unloaded").exists()
        await save(disabled=[name])
        assert (folder / "unloaded").exists()
        assert "probe_task" not in await _tasks(client, params)
        assert (await client.get(path, params=params)).status_code == 404

        await save(disabled=[])
        assert (await client.get(path, params=params)).json() == {"pid": pid, "answer": str(home)}
        await save(enabled=[])
        assert "probe_task" not in await _tasks(client, params)
        assert (await client.get(path, params=params)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_host_rebinds_dashboard_after_linked_home_reenable(launch, tmp_path, monkeypatch):
    linked = tmp_path / "linked-home"
    linked.symlink_to(launch, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(linked))
    name = "linkedprobe"
    folder = _install_task_plugin(linked, name)
    _plugins(linked, enabled=[name], isolation="host")
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **kw: SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="active"))]))
    path = f"/api/plugins/{name}/ping"
    async with _client() as client:
        assert "probe_task" in await _tasks(client, {})
        assert (await client.get(path)).json()["answer"] == "active"
        for disabled in ([name], []):
            reply = await client.put("/api/config", json={"config": {"plugins": {"disabled": disabled}}})
            assert reply.json() == {"ok": True}
            if disabled:
                assert (folder / "unloaded").exists()
                assert (await client.get(path)).status_code == 404
        assert "probe_task" in await _tasks(client, {})
        assert (await client.get(path)).json()["answer"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize(("manifest", "isolation"), [
    ('{"name":"ui"}', "in_process"),
    ('{"api":"  "}', "in_process"),
    ('{"api":true}', "in_process"),
    ('[]', "in_process"),
    ('{', "in_process"),
    ('{"name":"ui"}', "host"),
])
async def test_secondary_dashboard_without_api_respects_isolation(launch, manifest, isolation):
    beta = launch / "profiles" / "beta"
    beta.mkdir(parents=True)
    folder = _install_task_plugin(beta, "uiprobe")
    (folder / "dashboard" / "manifest.json").write_text(manifest, encoding="utf-8")
    _plugins(beta, enabled=["uiprobe"], isolation=isolation)
    async with _client() as client:
        assert "probe_task" in await _tasks(client, {"profile": "beta"})
    pid = int((folder / "registered").read_text(encoding="utf-8"))
    assert (pid != os.getpid()) == (isolation == "host")


@pytest.mark.asyncio
async def test_config_refreshes_only_the_changed_profiles_plugin_hub(launch, monkeypatch):
    from hermes_cli import plugins_cmd

    beta = launch / "profiles" / "beta"
    beta.mkdir(parents=True)
    for home in (launch, beta):
        _plugins(home)
    _install_task_plugin(beta, "hubprobe")
    monkeypatch.setattr("hermes_cli.plugin_catalog.resolved_removed_entries", list)
    monkeypatch.setattr("hermes_cli.web_server_memory._discover_memory_provider_statuses", list)
    monkeypatch.setattr(dashboard, "_PLUGINS_HUB_CACHE_TTL_SECONDS", 600)
    scans, discover = [], plugins_cmd._discover_all_plugins

    def scan():
        scans.append(get_hermes_home())
        return discover()

    reading, release = threading.Event(), threading.Event()

    def slow_inventory():
        reading.set()  # The hub has read the old enable lists but has not cached them yet.
        assert release.wait(15)
        return []

    monkeypatch.setattr(plugins_cmd, "_discover_all_plugins", scan)
    async with _client() as client:
        async def hub(profile=None):
            response = await client.get("/api/dashboard/plugins/hub", params={"profile": profile})
            assert response.status_code == 200, response.text
            return {row["name"]: row["runtime_status"] for row in response.json()["plugins"]}

        assert "hubprobe" not in await hub()
        body = {"profile": "beta", "config": {"plugins": {"enabled": ["hubprobe"]}}}
        with monkeypatch.context() as patch:
            patch.setattr("hermes_cli.web_server_memory._discover_memory_provider_statuses", slow_inventory)
            pending = asyncio.create_task(hub("beta"))
            try:
                assert await asyncio.to_thread(reading.wait, 15)
                assert (await client.put("/api/config", json=body)).json() == {"ok": True}
            finally:
                release.set()
                previous = await pending
        assert previous["hubprobe"] == "inactive"
        assert (await hub("beta"))["hubprobe"] == "enabled"
        body["config"]["plugins"] = {"disabled": ["hubprobe"]}
        assert (await client.put("/api/config", json=body)).json() == {"ok": True}
        assert (await hub("beta"))["hubprobe"] == "disabled"
        assert "hubprobe" not in await hub()
        assert scans == [launch, beta, beta, beta]
