"""[CN-fork] P-245: an upgrade and a manual sync both honor the selected profile."""

import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home, get_hermes_home_override, mark_named_profile_deleted
from tests.hermes_cli.test_web_server_skills_profiles import _write_skill
from tests.waiting import wait_until
from tools import skills_sync

pytest_plugins = ["tests.hermes_cli.test_web_server_skills_profiles"]

MARKER = ".no-bundled-skills"
SYNC = "/api/skills/sync?profile=researcher"
LIST = "/api/skills?profile=researcher"


def _names(home: Path) -> set[str]:
    return {md.parent.name for md in (home / "skills").rglob("SKILL.md")}


@pytest.fixture
def researcher(isolated_profiles, tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    for name in ("hermes-agent", "artifacts", "maps"):
        _write_skill(bundle, name)
    monkeypatch.setattr(skills_sync, "_get_bundled_dir", lambda: bundle)
    monkeypatch.setattr(skills_sync, "_get_optional_dir", lambda: tmp_path / "optional")
    home = isolated_profiles["default"] / "profiles" / "researcher"
    _write_skill(home / "skills", "hermes-agent")
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (home / MARKER).touch()
    (home / "skills" / ".bundled_manifest").write_text(
        f"hermes-agent:{skills_sync.dir_hash(bundle / 'hermes-agent')}\n", encoding="utf-8"
    )
    return home


@pytest.mark.parametrize("entry", ["gateway", "dashboard"])
def test_upgrade_backfills_live_profiles_only(entry, researcher, isolated_profiles, monkeypatch):
    root = isolated_profiles["default"]
    retired = root / "profiles" / "retired"
    retired.mkdir()
    (retired / "config.yaml").touch()
    mark_named_profile_deleted(retired)
    ghost = root / "profiles" / "ghost"
    ghost.mkdir()
    (ghost / MARKER).touch()
    threads = {}
    original = skills_sync.sync_skills

    def observe_sync(*, quiet):
        threads[get_hermes_home()] = threading.current_thread()
        return original(quiet=quiet)

    monkeypatch.setattr(skills_sync, "sync_skills", observe_sync)

    if entry == "gateway":
        from gateway.run_bootstrap import _start_gateway_configure_logging

        monkeypatch.setattr("hermes_logging.setup_logging", lambda **kwargs: None)
        monkeypatch.setattr("hermes_cli.security_audit_startup.log_startup_security_warnings", lambda **kwargs: None)
        _start_gateway_configure_logging(None)
    else:
        from hermes_cli.main_tui_launch import _sync_bundled_skills_quietly

        _sync_bundled_skills_quietly()

    assert "artifacts" in _names(root)
    wait_until(lambda: "artifacts" in _names(researcher), what="researcher's artifacts skill")
    assert _names(researcher) == {"artifacts", "hermes-agent"}
    assert (researcher / MARKER).is_file()
    assert not (retired / "skills").exists()
    assert not (ghost / "skills").exists()
    worker = isolated_profiles["worker_alpha"]
    wait_until(lambda: (worker / "skills" / ".bundled_manifest").exists(), what="full worker sync")
    assert threads[root] is threading.current_thread()
    assert threads[worker] is threads[researcher] and threads[worker] is not threads[root]
    threads[worker].join(timeout=10)
    assert not threads[worker].is_alive()
    assert _names(worker) == {"worker-skill", "hermes-agent", "artifacts", "maps"}
    assert get_hermes_home() == root


def test_manual_sync_and_explicit_opt_in_are_profile_local(client, researcher, isolated_profiles):
    root = isolated_profiles["default"]
    snapshot = ".skills_prompt_snapshot.json"
    (root / snapshot).write_text("default", encoding="utf-8")
    (researcher / snapshot).touch()
    response = client.post(SYNC)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True, "profile": "researcher", "copied": ["artifacts"], "updated": [],
        "skipped": 1, "opt_out_bundled_skills": True,
    }
    assert _names(researcher) == {"hermes-agent", "artifacts"}
    assert (researcher / MARKER).is_file()
    assert not (researcher / snapshot).exists()
    assert client.get(LIST).json()[0]["opt_out_bundled_skills"] is True
    assert client.get(LIST + "&include_meta=true").json()["opt_out_bundled_skills"] is True
    (researcher / snapshot).touch()
    response = client.post(SYNC, json={"clear_opt_out": True})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True, "profile": "researcher", "copied": ["maps"], "updated": [],
        "skipped": 2, "opt_out_bundled_skills": False,
    }
    assert not (researcher / MARKER).exists()
    assert not (researcher / snapshot).exists()
    assert _names(researcher) == {"hermes-agent", "artifacts", "maps"}
    assert client.get(LIST).json()[0]["opt_out_bundled_skills"] is False
    assert client.get(LIST + "&include_meta=true").json()["opt_out_bundled_skills"] is False
    assert get_hermes_home() == root
    assert _names(root) == {"dashboard-skill"}
    assert not (root / "skills" / ".bundled_manifest").exists()
    assert (root / snapshot).read_text(encoding="utf-8") == "default"


def test_full_sync_preserves_edits_deletions_and_curator_choices(researcher, isolated_profiles):
    worker = isolated_profiles["worker_alpha"]
    skills = worker / "skills"
    bundle = skills_sync._get_bundled_dir()
    skills_sync.sync_named_profile_skills()
    _write_skill(skills, "artifacts", "my edits")
    shutil.rmtree(skills / "maps")
    (skills / ".curator_suppressed").write_text("pruned\n", encoding="utf-8")
    for name in ("artifacts", "hermes-agent", "pruned", "new-skill"):
        _write_skill(bundle, name, "new version")

    skills_sync.sync_named_profile_skills()

    assert _names(worker) == {"worker-skill", "hermes-agent", "artifacts", "new-skill"}
    assert "my edits" in (skills / "artifacts" / "SKILL.md").read_text(encoding="utf-8")
    assert "new version" in (skills / "hermes-agent" / "SKILL.md").read_text(encoding="utf-8")
    assert "new version" in (researcher / "skills" / "artifacts" / "SKILL.md").read_text(encoding="utf-8")
    assert _names(researcher) == {"artifacts", "hermes-agent"}
    assert _names(isolated_profiles["default"]) == {"dashboard-skill"}


def test_sync_restores_scope_and_continues_after_profile_error(researcher, isolated_profiles, monkeypatch):
    original = skills_sync.sync_skills
    seen = []

    def failing_sync(*, quiet):
        home = get_hermes_home()
        seen.append((home, skills_sync._hermes_home(), skills_sync._skills_dir(), skills_sync._manifest_file()))
        if home == researcher:
            raise OSError("unreadable profile")
        return original(quiet=quiet)

    before = get_hermes_home_override()
    monkeypatch.setattr(skills_sync, "sync_skills", failing_sync)
    skills_sync.sync_named_profile_skills()
    worker = isolated_profiles["worker_alpha"]
    assert seen == [(home, home, home / "skills", home / "skills" / ".bundled_manifest")
                    for home in (researcher, worker)]
    assert get_hermes_home_override() == before
    assert "artifacts" in _names(worker)
    assert _names(isolated_profiles["default"]) == {"dashboard-skill"}


def test_background_sync_skips_busy_install_and_continues(researcher, isolated_profiles):
    from hermes_cli.web_server_profiles import _config_profile_scope
    from tools.skills_hub_install import hub_install_lock

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _config_profile_scope("researcher"), hub_install_lock():
            pool.submit(skills_sync.sync_named_profile_skills).result(timeout=10)

    assert _names(researcher) == {"hermes-agent"}
    assert "artifacts" in _names(isolated_profiles["worker_alpha"])
    assert _names(isolated_profiles["default"]) == {"dashboard-skill"}


def test_current_profile_and_empty_list_metadata(client, researcher, isolated_profiles):
    root = isolated_profiles["default"]
    shutil.rmtree(researcher / "skills")
    assert client.get(LIST).json() == []
    assert client.get(LIST + "&include_meta=true").json() == {"skills": [], "opt_out_bundled_skills": True}
    assert client.get("/api/skills?include_meta=true").json()["opt_out_bundled_skills"] is False
    before = set(researcher.rglob("*"))
    response = client.post("/api/skills/sync")
    assert response.status_code == 200, response.text
    assert response.json()["profile"] == "default"
    assert "maps" in _names(root)
    assert set(researcher.rglob("*")) == before
    assert _names(researcher) == set()


def test_sync_refuses_invalid_unknown_deleted_and_ambiguous_inputs(client, researcher):
    assert client.post("/api/skills/sync", params={"profile": "../researcher"}).status_code == 400
    assert client.post("/api/skills/sync?profile=missing").status_code == 404
    assert client.post(SYNC, json={"clear_opt_out": "true"}).status_code == 422
    assert client.post(SYNC, json={"profile": "default", "clear_opt_out": True}).status_code == 422
    mark_named_profile_deleted(researcher)
    assert client.post(SYNC, json={"clear_opt_out": True}).status_code == 404
    assert (researcher / MARKER).is_file()
    assert _names(researcher) == {"hermes-agent"}


@pytest.mark.platforms("posix")
def test_sync_refuses_redirects_and_non_file_markers(client, researcher, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config.yaml").touch()
    (researcher.parent / "alias").symlink_to(outside, target_is_directory=True)
    assert client.post("/api/skills/sync?profile=alias").status_code == 400
    marker = researcher / MARKER
    marker.unlink()
    marker.symlink_to(outside / "flag")
    for exists in (False, True):
        if exists:
            (outside / "flag").touch()
        assert client.post(SYNC, json={"clear_opt_out": True}).status_code == 400
        assert client.post(SYNC).status_code == 400
        skills_sync.sync_named_profile_skills()
        assert marker.is_symlink()
        assert (outside / "flag").exists() is exists
        assert not (outside / "skills").exists()
    marker.unlink()
    marker.mkdir()
    assert client.post(SYNC, json={"clear_opt_out": True}).status_code == 400
    assert _names(researcher) == {"hermes-agent"}


@pytest.mark.platforms("posix")
def test_linked_category_cannot_seed_the_default_home(client, researcher, isolated_profiles):
    root = isolated_profiles["default"]
    bundle = skills_sync._get_bundled_dir()
    _write_skill(bundle / "category", "linked")
    (bundle / "category" / "DESCRIPTION.md").write_text("outside", encoding="utf-8")
    (researcher / "skills" / "category").symlink_to(root / "skills", target_is_directory=True)

    response = client.post(SYNC, json={"clear_opt_out": True})

    assert response.status_code == 200, response.text
    assert "linked" not in response.json()["copied"]
    assert _names(root) == {"dashboard-skill"}
    assert not (root / "skills" / "DESCRIPTION.md").exists()
