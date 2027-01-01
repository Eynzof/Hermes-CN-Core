"""Contract consumed by the desktop backup planner."""
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from hermes_constants import get_hermes_home, mark_named_profile_deleted


@pytest.fixture
def root(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_policy_without_discovery_is_sorted_and_has_no_runtime_state(root):
    from hermes_cli import backup
    from hermes_cli.backup_contract import build_backup_data_contract
    from hermes_cli.home_data_layout import CREDENTIAL_STORE_DIRS, HOME_ENV_FILES, PROXY_TOKEN_FILE

    policy = build_backup_data_contract(root)
    assert policy.pop("schema_version") == 1
    assert all(values == sorted(set(values)) for values in policy.values())
    assert {key: set(values) for key, values in policy.items()} == {
        "excluded_dirs": backup._EXCLUDED_DIRS,
        "excluded_root_dirs": backup._EXCLUDED_ROOT_DIRS,
        "excluded_backup_root_dirs": backup._EXCLUDED_BACKUP_ROOT_DIRS,
        "cn_excluded_root_dirs": backup._CN_EXCLUDED_ROOT_DIRS,
        "host_managed_root_dirs": backup.HOST_MANAGED_ROOT_DIRS,
        "kept_cache_subdirs": backup._KEPT_CACHE_SUBDIRS,
        "sqlite_sidecar_suffixes": {ext + suffix for ext in (".db", ".sqlite", ".sqlite3")
                                    for suffix in ("-wal", "-shm", "-journal")},
        "excluded_suffixes": {".pyc", ".pyo", ".sock", ".tmp"},
        "excluded_names": backup._EXCLUDED_NAMES | {PROXY_TOKEN_FILE},
        "excluded_prefixes": set(backup._EXCLUDED_PREFIXES),
        "secret_files": {*HOME_ENV_FILES, "auth.json", ".anthropic_oauth.json"},
        "credential_store_dirs": set(CREDENTIAL_STORE_DIRS),
        "installation_shared_files": {"shared-state.db"},
    }


def test_discovery_binds_each_live_home_and_reports_provider_errors(root, tmp_path, monkeypatch):
    from hermes_cli import backup_keep_host
    from hermes_cli.backup_contract import build_backup_data_contract
    from plugins import memory

    installation = tmp_path / "other"
    work = installation / "profiles/work"
    for path in (work, installation / "profiles/.a.backup-staging-12", installation / "profiles/gone",
                 installation / "profiles/invalid.name", installation / "profiles/missing"):
        path.mkdir(parents=True)
        (path / "config.yaml").write_text("memory: {provider: absent}\n")
    mark_named_profile_deleted(installation / "profiles/gone")
    (installation / "profiles/shell").mkdir()
    (installation / "config.yaml").write_text("memory: {provider: broken}\n")
    (work / "config.yaml").write_text("memory: {provider: live}\n")
    external = tmp_path / "provider-data"
    external.mkdir()

    class Provider:
        def backup_paths(self):
            if get_hermes_home() == work:
                return [external, str(external)]
            raise RuntimeError("private details")

    def load(name, *, register_skills):
        assert register_skills is False
        return None if name == "absent" else Provider()

    monkeypatch.setattr(memory, "load_memory_provider", load)
    monkeypatch.setattr(backup_keep_host, "_bot_platforms", lambda: {"bot": ("Bot", ("BOT_TOKEN",))})
    data = build_backup_data_contract(installation, include_runtime_discovery=True)
    assert get_hermes_home() == root
    assert [entry["name"] for entry in data["profiles"]] == ["default", "missing", "work"]
    default, missing, named = data["profiles"]
    assert default["relative_home"] == "." and default["memory_provider"] == "broken"
    assert "RuntimeError" in default["external_backup_error"]
    assert "private details" not in str(data)
    assert missing["memory_provider"] == "absent" and missing["external_backup_error"]
    assert named == {"name": "work", "relative_home": "profiles/work", "memory_provider": "live",
                     "external_backup_paths": [str(external)], "external_backup_error": None}
    assert data["bot_platforms"] == {"bot": {"label": "Bot", "enable_env": ["BOT_TOKEN"]}}


def test_get_backup_contract_requires_auth_and_discovers_the_installation(root, tmp_path, monkeypatch,
                                                                       install_memory_provider):
    from hermes_cli import web_server

    work = root / "profiles/work"
    install_memory_provider(work, ".external")
    (tmp_path / ".external").mkdir()
    (root / "config.yaml").write_text("memory: {provider: builtin}\n")
    (work / "config.yaml").write_text("memory: {provider: declaring}\n")
    monkeypatch.setenv("HERMES_HOME", str(work))
    client = TestClient(web_server.app, base_url="http://127.0.0.1")
    url = "/api/ops/backup-contract"
    # Importing the dashboard can already have seeded the launch home. Observe the request itself.
    before = {p.relative_to(root) for p in root.rglob("*") if "__pycache__" not in p.parts}
    assert client.get(url).status_code == 401
    response = client.get(url, headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN})
    assert response.status_code == 200
    data = response.json()
    assert data["schema_version"] == 1
    default, named = data["profiles"]
    assert default["name"] == "default" and default["external_backup_error"] is None
    assert named["external_backup_paths"] == [str(tmp_path / ".external")]
    assert data["bot_platforms"]
    assert not (work / "backups").exists() and not (root / "backups").exists()
    # The GET must neither initialize profiles nor suppress the next ordinary config backup.
    assert {p.relative_to(root) for p in root.rglob("*") if "__pycache__" not in p.parts} == before
    from hermes_cli.config import load_config
    from hermes_cli.config_backups import list_config_backups
    load_config()
    assert list_config_backups(work / "config.yaml", "good")


@pytest.mark.platforms("posix")
def test_discovery_does_not_walk_linked_homes(root, tmp_path):
    from hermes_cli.backup_contract import build_backup_data_contract

    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "linked").mkdir(parents=True)
    (elsewhere / "linked/config.yaml").write_text("memory: {provider: private}\n")
    profiles = root / "profiles"
    profiles.symlink_to(elsewhere, target_is_directory=True)
    assert [p["name"] for p in build_backup_data_contract(root, include_runtime_discovery=True)["profiles"]] == ["default"]
    profiles.unlink()
    profiles.mkdir()
    (profiles / "alias").symlink_to(elsewhere / "linked", target_is_directory=True)
    assert [p["name"] for p in build_backup_data_contract(root, include_runtime_discovery=True)["profiles"]] == ["default"]


def test_profile_only_grant_cannot_read_other_profiles(root):
    from fastapi import FastAPI
    from hermes_cli.web_routers import ops

    app = FastAPI()
    app.include_router(ops.router)

    @app.middleware("http")
    async def scoped(request, call_next):
        request.state.native_http_principal = {"profile_id": str(root / "profiles/work")}
        return await call_next(request)

    assert TestClient(app).get("/api/ops/backup-contract").status_code == 403
