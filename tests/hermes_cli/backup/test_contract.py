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


# v1 is a wire contract. Pin the values Desktop consumes independently of the producer.
_POLICY_V1 = {
    "schema_version": 1,
    "excluded_dirs": sorted([
        "hermes-agent", "__pycache__", ".git", "node_modules", "backups", "state-snapshots",
        "checkpoints", "browser-profiles", "browser-profile", ".venv", "venv", "site-packages",
        ".cache", ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ]),
    "excluded_root_dirs": ["installs", "models", "node", "runtimes", "tools"],
    "excluded_backup_root_dirs": [
        "browser_profiles", "bws_cache.enc.json", "bws_cache.json", "op_cache.json", "photon-sidecar.json",
    ],
    "cn_excluded_root_dirs": ["extensions", "overrides"],
    "host_managed_root_dirs": ["lost+found", "portal-recovery"],
    "kept_cache_subdirs": ["audio", "citations", "documents", "generated", "images", "screenshots", "videos"],
    "sqlite_sidecar_suffixes": [
        ".db-journal", ".db-shm", ".db-wal", ".sqlite-journal", ".sqlite-shm", ".sqlite-wal",
        ".sqlite3-journal", ".sqlite3-shm", ".sqlite3-wal",
    ],
    "excluded_suffixes": [".pyc", ".pyo", ".sock", ".tmp"],
    "excluded_names": [".backup.lock", "cron.pid", "gateway.pid", "proxy_token"],
    "excluded_prefixes": ["state.db.pre-update-emergency-", "state.db.replaced-", "state.db.retired-wal-"],
    "secret_files": [".anthropic_oauth.json", ".env", ".op.env", "auth.json"],
    "credential_store_dirs": [
        "backend_migration", "matrix/store", "mcp-tokens", "pairing", "platforms/matrix/store",
        "platforms/pairing", "platforms/whatsapp/session", "vault", "whatsapp/session",
    ],
    "installation_shared_files": ["shared-state.db"],
}


def test_policy_without_discovery_is_sorted_and_has_no_runtime_state(root):
    from hermes_cli.backup_contract import build_backup_data_contract

    assert build_backup_data_contract(root) == _POLICY_V1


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


@pytest.mark.parametrize("name", ["default", "work"])
def test_native_ticket_discovers_only_its_own_profile(root, monkeypatch, name):
    from hermes_cli import backup_keep_host
    from plugins import memory
    from tests.hermes_cli.native_gateway_client import native_desktop_client

    work = root / "profiles/work"
    work.mkdir(parents=True)
    for profile, folder in (("default", root), ("work", work)):
        (folder / "config.yaml").write_text(f"memory: {{provider: data-{profile}}}\n")
    client = native_desktop_client(monkeypatch, {"work": work})
    granted = root if name == "default" else work
    inspected = []

    class Provider:
        def backup_paths(self):
            inspected.append(get_hermes_home())
            return []

    monkeypatch.setattr(memory, "load_memory_provider", lambda name, **kwargs: Provider())
    monkeypatch.setattr(backup_keep_host, "_bot_platforms", lambda: {
        "chat": (get_hermes_home().name, ("CHAT_ENABLED",))})

    url = "/api/ops/backup-contract"
    response = client.get(url, params={"profile": name} if name == "work" else {})
    assert response.status_code == 200, response.text
    assert response.json() == {
        **_POLICY_V1,
        "profiles": [{"name": name, "relative_home": granted.relative_to(root).as_posix(),
                      "memory_provider": f"data-{name}", "external_backup_paths": [], "external_backup_error": None}],
        "bot_platforms": {"chat": {"label": granted.name, "enable_env": ["CHAT_ENABLED"]}},
    }
    sibling = "work" if name == "default" else "default"
    assert client.get(url, params=[("profile", name), ("profile", sibling)]).status_code == 403
    assert inspected == [granted]


def test_malformed_config_discovery_leaves_recovery_to_the_next_normal_read(root):
    from hermes_cli import web_server
    from hermes_cli.config_backups import list_config_backups
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.config_read_errors import _CONFIG_PARSE_WARNED

    config = root / "config.yaml"
    config.write_text("memory: [\n")
    before = _CONFIG_PARSE_WARNED.copy()
    response = TestClient(web_server.app, base_url="http://127.0.0.1").get(
        "/api/ops/backup-contract", headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN})
    assert response.status_code == 200
    assert response.json()["profiles"][0]["external_backup_error"]
    assert not (root / "backups/config").exists()
    assert _CONFIG_PARSE_WARNED == before
    load_user_config_effective()
    assert [path.read_bytes() for path in list_config_backups(config, "corrupt")] == [config.read_bytes()]


def test_effective_read_without_backup_neither_warns_nor_copies_broken_yaml(root):
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.config_read_errors import _CONFIG_PARSE_WARNED

    (root / "config.yaml").write_text("memory: [\n")
    before = _CONFIG_PARSE_WARNED.copy()
    load_user_config_effective(backup=False)
    assert _CONFIG_PARSE_WARNED == before
    assert not (root / "backups/config").exists()


def test_inspecting_config_blocks_direct_recovery_copies(root):
    from hermes_cli.config_backend import inspecting_config
    from hermes_cli.config_backups import backup_config

    config = root / "config.yaml"
    config.write_text("memory: [\n")
    with inspecting_config():
        assert backup_config(config, "corrupt") is None
    assert not (root / "backups/config").exists()
    assert backup_config(config, "corrupt").is_file()
