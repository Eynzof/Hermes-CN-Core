"""The dashboard's toolset routes validate the toolset name against the TARGET profile's toolsets, the same
list ``GET /api/tools/toolsets?profile=`` shows: a plugin toolset installed only in a secondary profile
(spotify, homeassistant, ...) is configurable there and still unknown for the dashboard's own profile.
Real plugin directories, real loader, real config files under a temp home.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from threading import Event

import hermes_yaml as yaml
import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient

TOOLSET_PLUGIN = '''
def register(ctx):
    ctx.register_tool(
        name="work_ping", toolset="worktools",
        schema={"name": "work_ping", "description": "ping", "parameters": {"type": "object", "properties": {}}},
        handler=lambda args, **kw: "pong")
'''


@pytest.fixture
def homes(tmp_path, monkeypatch):
    from hermes_cli import plugins as plugins_mod

    root = tmp_path / "hermes_home"
    work = root / "profiles" / "work"
    plugin_dir = work / "plugins" / "worktools"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(yaml.safe_dump({"name": "worktools", "version": "1.0"}), encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(TOOLSET_PLUGIN, encoding="utf-8")
    (work / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["worktools"]}}), encoding="utf-8")
    (root / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "gpt-5"}}), encoding="utf-8")
    empty_bundled = tmp_path / "bundled"
    empty_bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: empty_bundled)
    from agent import secret_scope
    from tui_gateway import launch_profile_policy as lpp
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    monkeypatch.setattr(lpp, "_snapshot", None)
    plugins_mod._reset_plugin_managers_for_tests()
    yield root, work
    plugins_mod._reset_plugin_managers_for_tests()


@pytest.fixture
def client(homes):
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


def _config(home) -> str:
    return (home / "config.yaml").read_text(encoding="utf-8")


def test_a_toolset_installed_only_in_the_target_profile_can_be_enabled_there(client, homes):
    root, work = homes
    listed = client.get("/api/tools/toolsets?profile=work").json()
    assert "worktools" in {row["name"] for row in listed}

    resp = client.put("/api/tools/toolsets/worktools?profile=work", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    cli_toolsets = (yaml.safe_load(_config(work)).get("platform_toolsets") or {}).get("cli") or []
    assert "worktools" in cli_toolsets

    # The dashboard's own profile does not have the plugin: still unknown there, config untouched.
    before = _config(root)
    resp = client.put("/api/tools/toolsets/worktools", json={"enabled": True})
    assert resp.status_code == 400
    assert "Unknown toolset" in resp.text
    assert _config(root) == before


@pytest.mark.parametrize(("method", "path", "body", "scoped_answer"), [
    ("get", "/api/tools/toolsets/worktools/config", None, None),
    ("put", "/api/tools/toolsets/worktools/env", {"env": {}}, None),
    ("put", "/api/tools/toolsets/worktools/provider", {"provider": "x"}, "no configurable category"),
    ("post", "/api/tools/toolsets/worktools/post-setup", {"key": "nope"}, "Unknown post-setup key"),
])
def test_every_toolset_route_resolves_the_name_in_the_target_profile(client, method, path, body, scoped_answer):
    kwargs = {"json": body} if body is not None else {}
    resp = client.request(method.upper(), f"{path}?profile=work", **kwargs)
    assert "Unknown toolset" not in resp.text
    if scoped_answer is None:
        assert resp.status_code == 200, resp.text
    else:
        assert resp.status_code == 400 and scoped_answer in resp.text

    resp = client.request(method.upper(), path, **kwargs)
    assert resp.status_code == 400 and "Unknown toolset" in resp.text


def test_an_unset_stt_provider_reports_what_autodetect_runs_in_that_profile(client, homes, monkeypatch):
    """Unset stt.provider is autodetect: the picker must name what a transcription would actually run
    for THIS profile (a cloud key there wins over a missing local engine), not assume Local Whisper."""
    _root, work = homes
    (work / ".env").write_text("GROQ_API_KEY=gsk-work\n", encoding="utf-8")
    for key in ("GROQ_API_KEY", "OPENAI_API_KEY", "VOICE_TOOLS_OPENAI_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
                "ELEVENLABS_API_KEY", "DEEPINFRA_API_KEY", "HERMES_LOCAL_STT_COMMAND"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    from speech.transcription import transcriber
    monkeypatch.setattr(transcriber, "_HAS_FASTER_WHISPER", False)
    monkeypatch.setattr(transcriber, "_has_local_command", lambda: False)
    monkeypatch.setattr(transcriber, "_HAS_OPENAI", True)

    assert client.get("/api/tools/toolsets/stt/config?profile=work").json()["stt_auto_provider"] == "groq"
    assert client.get("/api/tools/toolsets/stt/config").json()["stt_auto_provider"] == "none"


def test_the_stt_pick_reports_the_keys_it_owns_and_what_it_wrote(client, homes):
    """The page saves stt.provider only through the pick, so the route names the keys a pick writes
    (from the writer itself) and answers each pick with exactly what it wrote."""
    _root, work = homes
    keys = client.get("/api/tools/toolsets/stt/config?profile=work").json()["selection_keys"]
    assert keys == ["stt.provider"]

    answer = client.put("/api/tools/toolsets/stt/provider?profile=work", json={"provider": "Groq"}).json()
    assert answer["written"] == {"stt.provider": "groq"}
    assert "provider: groq" in _config(work)


def test_stt_rows_tell_an_unentitled_nous_plan_from_signed_out_and_offer_xai_its_key(client, homes, monkeypatch):
    """Signing in cannot fix a plan without the feature, so the managed row says which; the xAI row
    carries XAI_API_KEY, the credential the runtime accepts beside its OAuth sign-in."""
    import hermes_cli.nous_subscription as subscription
    from hermes_cli.nous_account import NousPortalAccountInfo

    monkeypatch.delenv("XAI_API_KEY", raising=False)

    def rows_for(source: str) -> dict:
        account = NousPortalAccountInfo(logged_in=True, source=source, fresh=True, paid_service_access=False)
        monkeypatch.setattr(subscription, "get_nous_portal_account_info", lambda **kw: account)
        return {row["name"]: row for row in client.get("/api/tools/toolsets/stt/config").json()["providers"]}

    rows = rows_for("account_api")
    assert rows["Nous Subscription"]["status"] == "needs_auth"
    assert rows["Nous Subscription"]["auth_detail"] == "not_entitled"
    assert [env["key"] for env in rows["xAI"]["alt_env_vars"]] == ["XAI_API_KEY"]
    assert rows["xAI"]["env_vars"] == []
    # A failed lookup (refused token, outage) proves nothing about the plan: sign-in stays.
    assert rows_for("error")["Nous Subscription"]["auth_detail"] == "signed_out"


def test_plugin_stt_readiness_runs_in_the_target_profiles_secret_scope(client, homes, monkeypatch):
    """The documented plugin contract: is_available() reads credentials with get_secret, and the
    picker calls it inside the target profile's scope, so a key in one profile's .env counts there only."""
    from agent import transcription_registry
    from agent.secret_scope import get_secret
    from agent.transcription_provider import TranscriptionProvider

    class ScopedASR(TranscriptionProvider):
        @property
        def name(self):
            return "scoped-asr"

        def is_available(self):
            return bool(get_secret("SCOPED_ASR_KEY"))

        def transcribe(self, file_path, **kwargs):
            return {"success": True, "transcript": "", "provider": self.name}

    _root, work = homes
    monkeypatch.delenv("SCOPED_ASR_KEY", raising=False)
    (work / ".env").write_text("SCOPED_ASR_KEY=work-only\n", encoding="utf-8")
    transcription_registry._reset_for_tests()
    transcription_registry.register_provider(ScopedASR())
    try:
        def status(query: str) -> str:
            rows = client.get(f"/api/tools/toolsets/stt/config{query}").json()["providers"]
            return next(row["status"] for row in rows if row.get("stt_provider") == "scoped-asr")

        assert status("?profile=work") == "ready"
        assert status("") == "needs_setup"
    finally:
        transcription_registry._reset_for_tests()



@pytest.mark.parametrize("order", [("browser", "list"), ("list", "browser")])
def test_cold_toolset_reads_keep_profile_providers_without_full_discovery(client, homes, monkeypatch, order):
    """A warm launch profile must neither donate its keys nor force a second gateway plugin boot."""
    from agent import browser_registry
    from hermes_cli import plugins
    from hermes_cli.plugin_identity import bundled_plugins_dir
    from hermes_cli.web_server_profiles import _config_profile_scope

    root, work = homes
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", bundled_plugins_dir)
    (root / ".env").write_text("BROWSERBASE_API_KEY=launch-only\n", encoding="utf-8")
    (work / ".env").write_text("FIRECRAWL_API_KEY=work-only\n", encoding="utf-8")
    (work / "config.yaml").write_text(
        "browser: {cloud_provider: firecrawl}\nplugins: {enabled: [worktools]}\n"
        "platform_toolsets: {cli: [browser, worktools]}\n", encoding="utf-8")
    # A regular user plugin can register both a toolset and a provider without declaring either.
    (work / "plugins" / "worktools" / "__init__.py").write_text(TOOLSET_PLUGIN + """
    ctx.register_browser_provider(WorkBrowser())

from agent.browser_provider import BrowserProvider

class WorkBrowser(BrowserProvider):
    name = "work-browser"
    def is_available(self): return True
    def create_session(self, task_id): raise NotImplementedError
    def close_session(self, session_id): raise NotImplementedError
    def emergency_cleanup(self, session_id): pass
""", encoding="utf-8")
    plugins.discover_plugins()
    with _config_profile_scope("work"):
        manager = plugins.get_plugin_manager()
    sweeps = []
    discover = manager._discover_and_load_inner

    def track_sweep():
        sweeps.append(True)
        discover()

    monkeypatch.setattr(manager, "_discover_and_load_inner", track_sweep)
    paths = {"list": "/api/tools/toolsets", "browser": "/api/tools/toolsets/browser/config"}
    results = {}
    for key in order:
        response = client.get(paths[key], params={"profile": "work"})
        assert response.status_code == 200, response.text
        results[key] = response.json()
        assert not sweeps, f"{key} booted the full plugin manager"

    listing = {row["name"]: row for row in results["list"]}
    assert listing["browser"]["enabled"] and listing["browser"]["configured"]
    assert listing["worktools"]["enabled"]
    assert "work_ping" in listing["worktools"]["tools"]
    matrix = results["browser"]
    rows = {row["name"]: row for row in matrix["providers"]}
    assert {"Local Browser", "Lightpanda", "Nous Subscription (Browser Use cloud)", "work-browser"} <= rows.keys()
    assert matrix["active_provider"] == "Firecrawl"
    assert rows["Firecrawl"]["status"] == "ready"
    assert rows["Firecrawl"]["env_vars"][0]["is_set"] is True
    assert rows["Browserbase"]["status"] == "needs_keys"
    assert not any(e["is_set"] for e in rows["Browserbase"]["env_vars"])
    assert browser_registry.get_provider("work-browser") is None
    with _config_profile_scope("work"):
        # Browser Use is registered but intentionally only offered through the managed picker row.
        assert browser_registry.get_provider("browser-use") is not None
        custom = browser_registry.get_provider("work-browser")
        assert custom is not None
        plugins.discover_plugins()
        assert sweeps and browser_registry.get_provider("work-browser") is custom


@pytest.mark.parametrize("toolset", ["browser", "web", "tts", "image_gen", "video_gen", "stt"])
def test_toolset_matrix_uses_one_subscription_snapshot(client, monkeypatch, toolset):
    from hermes_cli import nous_subscription, tools_config

    calls = []
    lookup = nous_subscription.get_nous_subscription_features

    def track(config, *, force_fresh=False):
        calls.append(force_fresh)
        return lookup(config, force_fresh=force_fresh)

    for module in (tools_config, nous_subscription):
        monkeypatch.setattr(module, "get_nous_subscription_features", track)
    response = client.get(f"/api/tools/toolsets/{toolset}/config?profile=work")
    assert response.status_code == 200, response.text
    assert calls == [False]


def test_browser_read_respects_disabled_backends_without_loading_unrelated_plugins(client, homes, monkeypatch):
    from hermes_cli import plugins
    from hermes_cli.plugin_identity import bundled_plugins_dir
    from hermes_cli.web_server_profiles import _config_profile_scope

    _root, work = homes
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", bundled_plugins_dir)
    (work / "config.yaml").write_text(
        "plugins: {disabled: [browser/firecrawl]}\nbrowser: {cloud_provider: local, engine: lightpanda}\n",
        encoding="utf-8")
    plugins.discover_plugins()
    with _config_profile_scope("work"):
        manager = plugins.get_plugin_manager()
    imported = []
    load = manager._load_directory_module

    def track(manifest, **kwargs):
        imported.append(manifest.key)
        return load(manifest, **kwargs)

    monkeypatch.setattr(manager, "_load_directory_module", track)
    path = "/api/tools/toolsets/browser/config"
    matrix = client.get(path, params={"profile": "work"}).json()
    assert matrix["active_provider"] == "Lightpanda"
    assert "Firecrawl" not in {p["name"] for p in matrix["providers"]}
    assert "Firecrawl" in {p["name"] for p in client.get(path).json()["providers"]}
    assert imported and all(key.startswith("browser/") for key in imported)


@pytest.mark.parametrize("route", ["browser/config", ""])
def test_toolset_read_waits_out_reload_but_does_not_lock_the_portal_lookup(client, monkeypatch, route):
    """A config PUT can unload providers during a slow lookup. The GET must see the completed reload."""
    from hermes_cli import nous_subscription, plugins, tools_config
    from hermes_cli.plugin_identity import bundled_plugins_dir
    from hermes_cli.web_server_profiles import _config_profile_scope

    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", bundled_plugins_dir)
    path = "/api/tools/toolsets" + (f"/{route}" if route else "") + "?profile=work"

    def check_rows(response):
        assert response.status_code == 200, response.text
        if route:
            assert {"Browserbase", "Firecrawl"} <= {p["name"] for p in response.json()["providers"]}
        else:
            assert "work_ping" in {row["name"]: row["tools"] for row in response.json()}.get("worktools", [])

    check_rows(client.get(path))
    with _config_profile_scope("work"):
        manager = plugins.get_plugin_manager()
    lookup = nous_subscription.get_nous_subscription_features
    reload_plugins = manager._discover_and_load_inner
    fetching, unloaded, resume = Event(), Event(), Event()

    def slow_lookup(config):
        features = lookup(config)
        fetching.set()
        assert unloaded.wait(15), "Portal lookup blocked plugin reload"
        return features

    def pause_after_unload():
        unloaded.set()
        assert resume.wait(15)
        reload_plugins()

    monkeypatch.setattr(nous_subscription if route else tools_config, "get_nous_subscription_features", slow_lookup)
    monkeypatch.setattr(manager, "_discover_and_load_inner", pause_after_unload)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(client.get, path)
        try:
            assert fetching.wait(15)
            writing = pool.submit(client.put, "/api/config?profile=work",
                                  json={"config": {"plugins": {"disabled": ["unused-plugin"]}}})
            assert unloaded.wait(15), "reload never reached the unregistered state"
            wait([reading], timeout=2)  # A reader without the lock could return incomplete rows here.
        finally:
            resume.set()
        response = reading.result(timeout=30)
        assert writing.result(timeout=30).status_code == 200
    check_rows(response)


def test_slow_vision_probe_does_not_block_the_browser_picker(client, monkeypatch):
    from agent import auxiliary_client

    probing, resume = Event(), Event()

    def probe():
        probing.set()
        assert resume.wait(20)
        return "test", object(), "model"

    monkeypatch.setattr(auxiliary_client, "resolve_vision_provider_client", probe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        listing = pool.submit(client.get, "/api/tools/toolsets?profile=work")
        try:
            assert probing.wait(15)
            picker = pool.submit(client.get, "/api/tools/toolsets/browser/config?profile=work")
            assert picker.result(timeout=10).status_code == 200
        finally:
            resume.set()
        rows = listing.result(timeout=15).json()
    assert next(row["configured"] for row in rows if row["name"] == "vision")


def test_user_platform_can_register_undeclared_tools_on_first_read(client, homes):
    _, work = homes
    (work / "plugins" / "worktools" / "plugin.yaml").write_text(
        "name: worktools\nkind: platform\n", encoding="utf-8")
    listing = client.get("/api/tools/toolsets?profile=work").json()
    assert "work_ping" in {row["name"]: row["tools"] for row in listing}.get("worktools", [])


def test_cold_toolset_read_loads_transitive_bundled_dependencies(client, homes):
    from hermes_cli.plugins import get_bundled_plugins_dir

    _, work = homes
    bundled = get_bundled_plugins_dir()
    for directory, manifest, body in [
        ("helpers/base", "name: foundation", "pass"),
        ("bridge", "name: bridge\nrequires_plugins: [foundation]", "assert ctx.has_plugin('helpers/base')"),
    ]:
        plugin = bundled / directory
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text(manifest, encoding="utf-8")
        (plugin / "__init__.py").write_text(f"def register(ctx):\n    {body}\n", encoding="utf-8")
    user = work / "plugins" / "worktools"
    (user / "plugin.yaml").write_text("name: worktools\nrequires_plugins: [bridge]\n", encoding="utf-8")
    (user / "__init__.py").write_text(TOOLSET_PLUGIN.replace(
        "    ctx.register_tool(", "    assert ctx.has_plugin('bridge')\n    ctx.register_tool("), encoding="utf-8")
    (work / "config.yaml").write_text("plugins: {enabled: [worktools, bridge, helpers/base]}\n", encoding="utf-8")
    listing = client.get("/api/tools/toolsets?profile=work").json()
    assert "work_ping" in {row["name"]: row["tools"] for row in listing}.get("worktools", [])
