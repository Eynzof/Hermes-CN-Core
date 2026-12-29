"""[CN-fork] P-215 regression tests: offline optional skills packaging/resolution,
official catalog offline metadata & zero-network sync install, and profile-safe
``DELETE /api/skills``."""

from __future__ import annotations

import json
import os
import runpy
import shutil
import socket
import sys
from pathlib import Path

import pytest

from tests.hermes_cli.test_web_server_skills_profiles import _write_skill

# Reuse sibling fixtures (`isolated_profiles`, `client`).
pytest_plugins = ["tests.hermes_cli.test_web_server_skills_profiles"]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_optional_skill(
    root: Path,
    rel_dir: str,
    *,
    name: str | None = None,
    description: str = "Offline optional skill",
    upstream: dict[str, str] | None = None,
    extra_files: dict[str, str] | None = None,
) -> Path:
    skill_dir = root / rel_dir
    skill_dir.mkdir(parents=True, exist_ok=True)
    slug = skill_dir.name
    display = name or slug
    fm_lines = [
        "---",
        f"name: {display}",
        f"description: {description}",
    ]
    if upstream is not None:
        fm_lines.extend([
            "metadata:",
            "  hermes:",
            "    tags: [stub]",
            "    upstream:",
            f"      repo: {upstream['repo']}",
            f"      path: {upstream['path']}",
        ])
    else:
        fm_lines.extend([
            "metadata:",
            "  hermes:",
            "    tags: [offline]",
        ])
    fm_lines.extend(["---", "", f"# {display}", "", "Use this skill locally."])
    (skill_dir / "SKILL.md").write_text("\n".join(fm_lines) + "\n", encoding="utf-8")
    for rel, text in (extra_files or {}).items():
        target = skill_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return skill_dir


@pytest.fixture
def block_all_network(monkeypatch):
    """Fail immediately if any outbound network or GitHub fallback path is invoked."""
    calls: list[str] = []

    def _deny(label: str):
        def _boom(*args, **kwargs):
            calls.append(label)
            raise AssertionError(f"Unexpected outbound network call via {label}: {args!r} {kwargs!r}")
        return _boom

    import httpx
    from tools.skills_hub_official import OptionalSkillSource

    monkeypatch.setattr(OptionalSkillSource, "_fetch_from_live_repo", _deny("_fetch_from_live_repo"))
    monkeypatch.setattr(OptionalSkillSource, "_fetch_from_upstream", _deny("_fetch_from_upstream"))
    monkeypatch.setattr(OptionalSkillSource, "_get_github", _deny("_get_github"))
    monkeypatch.setattr(httpx, "get", _deny("httpx.get"))
    monkeypatch.setattr(httpx, "request", _deny("httpx.request"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    return calls


@pytest.fixture
def synthetic_optional_catalog(tmp_path, monkeypatch):
    """Isolated optional-skills directory containing both offline builtin skills and an upstream stub."""
    opt_root = tmp_path / "optional-skills"
    _write_optional_skill(
        opt_root,
        "creative/local-sketch",
        description="Complete offline creative skill",
        extra_files={"references/guide.md": "Local reference doc.\n"},
    )
    _write_optional_skill(
        opt_root,
        "mlops/training/nested-trainer",
        name="Nested Trainer Display",
        description="Nested offline skill with custom display name",
    )
    _write_optional_skill(
        opt_root,
        "creative/remote-stub",
        description="Catalog stub fetched from upstream GitHub",
        upstream={"repo": "example-org/remote-stub", "path": "skills/remote-stub"},
    )
    monkeypatch.setenv("HERMES_OPTIONAL_SKILLS", str(opt_root))
    return opt_root


class TestFrozenOptionalSkillsResolution:
    def test_optional_skill_source_resolves_meipass_when_frozen(self, tmp_path, monkeypatch, block_all_network):
        from tools.skills_hub_official import OptionalSkillSource

        fake_internal = tmp_path / "dist" / "hermes-runtime" / "_internal"
        _write_optional_skill(fake_internal / "optional-skills", "creative/frozen-demo")

        monkeypatch.delenv("HERMES_OPTIONAL_SKILLS", raising=False)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(fake_internal), raising=False)

        source = OptionalSkillSource()
        assert source._optional_dir == fake_internal / "optional-skills"
        metas = source.list_local()
        assert [m.identifier for m in metas] == ["official/creative/frozen-demo"]
        assert metas[0].trust_level == "builtin"
        assert block_all_network == []

        # Explicit HERMES_OPTIONAL_SKILLS override still wins over _MEIPASS.
        override = tmp_path / "override-optional"
        _write_optional_skill(override, "devops/override-demo")
        monkeypatch.setenv("HERMES_OPTIONAL_SKILLS", str(override))
        assert OptionalSkillSource()._optional_dir == override

    def test_startup_fast_project_root_resolves_frozen_internal_optional_skills(self, tmp_path):
        from hermes_constants import get_optional_skills_dir

        fake_internal = tmp_path / "dist" / "hermes-runtime" / "_internal"
        (fake_internal / "hermes_cli").mkdir(parents=True)
        (fake_internal / "optional-skills").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "hermes_cli" / "_startup_fast.py", fake_internal / "hermes_cli" / "_startup_fast.py")

        project_root_str = runpy.run_path(str(fake_internal / "hermes_cli" / "_startup_fast.py"))["project_root_str"]
        resolved = get_optional_skills_dir(Path(project_root_str()) / "optional-skills")
        assert resolved == Path(os.path.realpath(fake_internal)) / "optional-skills"

    def test_repo_optional_skills_catalog_has_over_100_offline_builtin_skills(self, monkeypatch, block_all_network):
        from tools.skills_hub_official import OptionalSkillSource

        monkeypatch.delenv("HERMES_OPTIONAL_SKILLS", raising=False)
        skills = OptionalSkillSource().list_local()
        builtin = [m for m in skills if m.trust_level == "builtin"]
        assert len(skills) >= 100
        assert len(builtin) >= 100
        assert block_all_network == []


class TestOfficialCatalogOfflineMetadata:
    def test_official_list_reports_offline_available_and_filters_offline_only(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        resp = client.get("/api/skills/hub/official")
        assert resp.status_code == 200, resp.text
        rows = {row["identifier"]: row for row in resp.json()["skills"]}
        assert set(rows) == {
            "official/creative/local-sketch",
            "official/mlops/training/nested-trainer",
            "official/creative/remote-stub",
        }
        assert rows["official/creative/local-sketch"]["offline_available"] is True
        assert rows["official/creative/local-sketch"]["category"] == "creative"
        assert rows["official/creative/local-sketch"]["installed"] is False
        assert rows["official/mlops/training/nested-trainer"]["offline_available"] is True
        assert rows["official/creative/remote-stub"]["offline_available"] is False
        assert rows["official/creative/remote-stub"]["trust_level"] == "trusted"

        filtered = client.get("/api/skills/hub/official", params={"offline_only": "true"})
        assert filtered.status_code == 200, filtered.text
        filtered_ids = {row["identifier"] for row in filtered.json()["skills"]}
        assert filtered_ids == {
            "official/creative/local-sketch",
            "official/mlops/training/nested-trainer",
        }
        assert all(row["offline_available"] is True for row in filtered.json()["skills"])
        assert block_all_network == []

    def test_official_list_installed_flag_is_isolated_per_profile(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        resp = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert resp.status_code == 200, resp.text

        worker_rows = {
            row["identifier"]: row
            for row in client.get("/api/skills/hub/official", params={"profile": "worker_alpha"}).json()["skills"]
        }
        default_rows = {
            row["identifier"]: row
            for row in client.get("/api/skills/hub/official", params={"profile": "default"}).json()["skills"]
        }
        assert worker_rows["official/creative/local-sketch"]["installed"] is True
        assert default_rows["official/creative/local-sketch"]["installed"] is False
        assert client.get("/api/skills/hub/official", params={"profile": "ghost"}).status_code == 404
        assert block_all_network == []


class TestOfflineOfficialSkillInstall:
    def test_sync_install_writes_files_lock_and_cleans_quarantine_zero_network(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network, monkeypatch
    ):
        from hermes_cli.web_routers import skills as skills_router
        from tools.skills_hub import HubLockFile

        cleared = []
        monkeypatch.setattr(skills_router, "_clear_skills_prompt_cache", lambda: cleared.append(True))

        resp = client.post(
            "/api/skills/hub/official/install",
            params={"profile": "worker_alpha"},
            json={"identifier": "official/creative/local-sketch"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["name"] == "local-sketch"
        assert body["identifier"] == "official/creative/local-sketch"
        assert body["install_path"] == "creative/local-sketch"
        assert body["already_installed"] is False
        assert body["message"]
        assert cleared == [True]
        assert block_all_network == []

        worker_skill = isolated_profiles["worker_alpha"] / "skills" / "creative" / "local-sketch"
        assert (worker_skill / "SKILL.md").is_file()
        assert (worker_skill / "references" / "guide.md").read_text(encoding="utf-8") == "Local reference doc.\n"
        # Default profile must stay untouched.
        assert not (isolated_profiles["default"] / "skills" / "creative" / "local-sketch").exists()

        # Quarantine directory must have no leftover staging trees.
        quarantine = isolated_profiles["worker_alpha"] / "skills" / ".hub" / "quarantine"
        assert list(quarantine.iterdir()) == []

        # Lock file records exact official provenance under worker_alpha.
        lock = HubLockFile(isolated_profiles["worker_alpha"] / "skills" / ".hub" / "lock.json")
        entry = lock.get_installed("local-sketch")
        assert entry is not None
        assert entry["identifier"] == "official/creative/local-sketch"
        assert entry["source"] == "official"
        assert entry["trust_level"] == "builtin"
        assert entry["install_path"] == "creative/local-sketch"

        # Repeating install of the same official identifier is idempotent.
        repeat = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert repeat.status_code == 200, repeat.text
        repeat_body = repeat.json()
        assert repeat_body["ok"] is True
        assert repeat_body["already_installed"] is True
        assert repeat_body["install_path"] == "creative/local-sketch"
        assert block_all_network == []

    def test_sync_install_preserves_nested_category_path(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        resp = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["name"] == "nested-trainer"
        assert data["install_path"] == "mlops/training/nested-trainer"
        assert (isolated_profiles["default"] / "skills" / "mlops" / "training" / "nested-trainer" / "SKILL.md").is_file()
        assert block_all_network == []

    def test_sync_install_rejects_upstream_stub_traversal_non_official_and_missing(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        stub = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/remote-stub"},
        )
        assert stub.status_code == 422, stub.text

        for bad_id in (
            "",
            "   ",
            "github/owner/repo",
            "clawhub/local-sketch",
            "local-sketch",
            "official/",
            "official/../etc/passwd",
            "official/creative/../../etc/passwd",
            "official/creative\\local-sketch",
            "official/C:evil",
        ):
            bad = client.post("/api/skills/hub/official/install", json={"identifier": bad_id})
            assert bad.status_code == 400, f"{bad_id!r} -> {bad.status_code}: {bad.text}"

        # Category directory without SKILL.md and nonexistent skill -> 404.
        for missing_id in ("official/creative", "official/creative/does-not-exist"):
            missing = client.post("/api/skills/hub/official/install", json={"identifier": missing_id})
            assert missing.status_code == 404, f"{missing_id!r} -> {missing.status_code}: {missing.text}"

        # Unknown profile -> 404.
        unknown_prof = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "ghost"},
        )
        assert unknown_prof.status_code == 404
        assert block_all_network == []

    def test_sync_install_returns_409_on_different_source_or_existing_non_hub_target(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        from tools.skills_hub import HubLockFile

        # Case 1: different hub identifier already installed under the same skill name.
        lock = HubLockFile(isolated_profiles["default"] / "skills" / ".hub" / "lock.json")
        lock.record_install(
            name="local-sketch",
            source="clawhub",
            identifier="clawhub/local-sketch",
            trust_level="community",
            scan_verdict="safe",
            skill_hash="sha256:0000000000000000",
            install_path="local-sketch",
            files=["SKILL.md"],
        )
        conflict = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        )
        assert conflict.status_code == 409, conflict.text

        # Case 2: non-hub skill directory already exists at exact target install path.
        _write_skill(isolated_profiles["worker_alpha"] / "skills" / "creative", "local-sketch")
        dir_conflict = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert dir_conflict.status_code == 409, dir_conflict.text
        assert block_all_network == []

    def test_sync_install_supports_unique_bare_name_recovers_orphan_and_enforces_scan_gate(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network, monkeypatch
    ):
        # Unique bare official identifier resolves to its canonical category/name path.
        resp = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/local-sketch", "profile": "worker_alpha"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["identifier"] == "official/creative/local-sketch"
        assert resp.json()["install_path"] == "creative/local-sketch"

        # Ambiguous bare identifier across two categories -> 400.
        _write_optional_skill(synthetic_optional_catalog, "devops/local-sketch")
        ambig = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/local-sketch", "profile": "default"},
        )
        assert ambig.status_code == 400, ambig.text

        # Orphaned lock entry (directory removed externally) heals cleanly on reinstall.
        shutil.rmtree(isolated_profiles["worker_alpha"] / "skills" / "creative" / "local-sketch")
        healed = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert healed.status_code == 200, healed.text
        assert healed.json()["already_installed"] is False
        assert (isolated_profiles["worker_alpha"] / "skills" / "creative" / "local-sketch" / "SKILL.md").is_file()

        # Scan gate block -> 422, quarantine cleaned up, audit log records BLOCKED, not installed.
        monkeypatch.setattr(
            "tools.skills_guard.should_allow_install",
            lambda _result, force=False: (False, "blocked by test policy"),
        )
        blocked = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        )
        assert blocked.status_code == 422, blocked.text
        assert not (isolated_profiles["default"] / "skills" / "creative" / "local-sketch").exists()
        quarantine = isolated_profiles["default"] / "skills" / ".hub" / "quarantine"
        assert list(quarantine.iterdir()) == []
        audit = (isolated_profiles["default"] / "skills" / ".hub" / "audit.log").read_text(encoding="utf-8")
        assert "BLOCKED" in audit and "local-sketch" in audit
        assert block_all_network == []


class TestDeleteSkillEndpoint:
    def test_delete_hub_skill_uninstalls_dir_and_lock_entry(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network, monkeypatch
    ):
        from hermes_cli.web_routers import skills as skills_router
        from tools.skills_hub import HubLockFile

        install = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "worker_alpha"},
        )
        assert install.status_code == 200, install.text
        skill_dir = isolated_profiles["worker_alpha"] / "skills" / "mlops" / "training" / "nested-trainer"
        assert skill_dir.is_dir()

        cleared = []
        monkeypatch.setattr(skills_router, "_clear_skills_prompt_cache", lambda: cleared.append(True))

        # Delete by frontmatter display name (the name GET /api/skills returns).
        resp = client.delete(
            "/api/skills",
            params={"name": "Nested Trainer Display", "profile": "worker_alpha"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True
        assert resp.json()["name"] == "Nested Trainer Display"
        assert resp.json()["provenance"] == "hub"
        assert not skill_dir.exists()
        lock = HubLockFile(isolated_profiles["worker_alpha"] / "skills" / ".hub" / "lock.json")
        assert lock.get_installed("nested-trainer") is None
        assert cleared == [True]

        official_rows = {
            r["identifier"]: r
            for r in client.get("/api/skills/hub/official", params={"profile": "worker_alpha"}).json()["skills"]
        }
        assert official_rows["official/mlops/training/nested-trainer"]["installed"] is False
        assert block_all_network == []

    def test_delete_agent_skill_removes_synchronously_without_archiving(
        self, client, isolated_profiles, monkeypatch
    ):
        from hermes_cli.web_routers import skills as skills_router

        skills_dir = isolated_profiles["default"] / "skills"
        _write_skill(skills_dir / "custom-cat", "my-agent-skill")
        assert (skills_dir / "custom-cat" / "my-agent-skill" / "SKILL.md").is_file()

        cleared = []
        monkeypatch.setattr(skills_router, "_clear_skills_prompt_cache", lambda: cleared.append(True))

        resp = client.delete("/api/skills", params={"name": "my-agent-skill", "profile": "default"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["name"] == "my-agent-skill"
        assert body["provenance"] == "agent"
        assert not (skills_dir / "custom-cat" / "my-agent-skill").exists()
        # Foreground delete must NOT route to background review .archive/.
        assert not (skills_dir / ".archive" / "my-agent-skill").exists()
        assert cleared == [True]

    def test_delete_refuses_required_bundled_external_locked_and_bad_names(
        self, client, isolated_profiles, synthetic_optional_catalog, tmp_path
    ):
        default_home = isolated_profiles["default"]
        skills_dir = default_home / "skills"

        # Seed required + bundled skills.
        for name in ("artifacts", "hermes-agent", "hermes-agent-skill-authoring", "bundled-demo"):
            _write_skill(skills_dir, name)
        (skills_dir / ".bundled_manifest").write_text(
            "artifacts:h\nhermes-agent:h\nhermes-agent-skill-authoring:h\nbundled-demo:h\n",
            encoding="utf-8",
        )

        # Mount an external skills directory in default profile's config.yaml.
        ext_dir = tmp_path / "external-mount"
        _write_skill(ext_dir, "external-only-skill")
        (default_home / "config.yaml").write_text(
            f"skills:\n  external_dirs:\n    - {json.dumps(str(ext_dir))}\n",
            encoding="utf-8",
        )

        # Create a locked agent skill and a locked hub skill.
        _write_skill(skills_dir, "locked-agent-skill")
        assert client.put(
            "/api/skills/lock",
            params={"profile": "default"},
            json={"name": "locked-agent-skill", "locked": True},
        ).status_code == 200

        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        ).status_code == 200
        assert client.put(
            "/api/skills/lock",
            params={"profile": "default"},
            json={"name": "local-sketch", "locked": True},
        ).status_code == 200

        # Empty / traversal names -> 400.
        for bad in ("", "   ", "../escape", "cat/../escape", "/etc/passwd", "a\\b", "C:foo"):
            r = client.delete("/api/skills", params={"name": bad, "profile": "default"})
            assert r.status_code == 400, f"{bad!r} -> {r.status_code}: {r.text}"

        # Required skills -> 403.
        for req in ("artifacts", "hermes-agent", "hermes-agent-skill-authoring", "autonomous-ai-agents/hermes-agent"):
            r = client.delete("/api/skills", params={"name": req, "profile": "default"})
            assert r.status_code == 403, f"{req!r} -> {r.status_code}: {r.text}"
        assert (skills_dir / "artifacts" / "SKILL.md").is_file()

        # Bundled skill -> 403.
        r = client.delete("/api/skills", params={"name": "bundled-demo", "profile": "default"})
        assert r.status_code == 403, r.text
        assert (skills_dir / "bundled-demo" / "SKILL.md").is_file()

        # External skill -> 403, external dir untouched.
        r = client.delete("/api/skills", params={"name": "external-only-skill", "profile": "default"})
        assert r.status_code == 403, r.text
        assert (ext_dir / "external-only-skill" / "SKILL.md").is_file()

        # Locked agent & locked hub skills -> 409, both untouched.
        r_agent = client.delete("/api/skills", params={"name": "locked-agent-skill", "profile": "default"})
        assert r_agent.status_code == 409, r_agent.text
        assert (skills_dir / "locked-agent-skill" / "SKILL.md").is_file()

        r_hub = client.delete("/api/skills", params={"name": "local-sketch", "profile": "default"})
        assert r_hub.status_code == 409, r_hub.text
        assert (skills_dir / "creative" / "local-sketch" / "SKILL.md").is_file()

        # Corrupt .usage.json sidecar fails closed (never silently treats locked skills as unlocked).
        _write_skill(skills_dir, "corrupt-sidecar-victim")
        (skills_dir / ".usage.json").write_text("{corrupt json", encoding="utf-8")
        r_corrupt = client.delete("/api/skills", params={"name": "corrupt-sidecar-victim", "profile": "default"})
        assert r_corrupt.status_code == 409, r_corrupt.text
        assert (skills_dir / "corrupt-sidecar-victim" / "SKILL.md").is_file()

        # Missing skill -> 404.
        (skills_dir / ".usage.json").write_text("{}\n", encoding="utf-8")
        assert client.delete("/api/skills", params={"name": "no-such-skill", "profile": "default"}).status_code == 404

        # Pinned agent skill -> 409 via _pinned_guard, files untouched.
        _write_skill(skills_dir, "pinned-agent-skill")
        (skills_dir / ".usage.json").write_text(
            json.dumps({"pinned-agent-skill": {"created_by": "agent", "pinned": True}}) + "\n",
            encoding="utf-8",
        )
        r_pinned = client.delete("/api/skills", params={"name": "pinned-agent-skill", "profile": "default"})
        assert r_pinned.status_code == 409, r_pinned.text
        assert (skills_dir / "pinned-agent-skill" / "SKILL.md").is_file()

    def test_delete_cross_profile_isolation_and_multiplex_requires_profile(
        self, client, isolated_profiles, synthetic_optional_catalog
    ):
        from tools.skills_hub import HubLockFile

        # Both profiles have an identical user skill AND the same installed official skill.
        for home in isolated_profiles.values():
            _write_skill(home / "skills", "shared-user-skill")
        for prof in ("default", "worker_alpha"):
            assert client.post(
                "/api/skills/hub/official/install",
                json={"identifier": "official/creative/local-sketch", "profile": prof},
            ).status_code == 200

        # Delete both in worker_alpha only.
        r1 = client.delete("/api/skills", params={"name": "shared-user-skill", "profile": "worker_alpha"})
        r2 = client.delete("/api/skills", params={"name": "local-sketch", "profile": "worker_alpha"})
        assert r1.status_code == 200 and r1.json()["provenance"] == "agent"
        assert r2.status_code == 200 and r2.json()["provenance"] == "hub"

        # worker_alpha copies are gone; default copies and lock entry remain intact.
        assert not (isolated_profiles["worker_alpha"] / "skills" / "shared-user-skill").exists()
        assert not (isolated_profiles["worker_alpha"] / "skills" / "creative" / "local-sketch").exists()
        assert (isolated_profiles["default"] / "skills" / "shared-user-skill" / "SKILL.md").is_file()
        assert (isolated_profiles["default"] / "skills" / "creative" / "local-sketch" / "SKILL.md").is_file()
        default_lock = HubLockFile(isolated_profiles["default"] / "skills" / ".hub" / "lock.json")
        assert default_lock.get_installed("local-sketch") is not None

        # Multi-profile hosting is now active (worker_alpha was scoped above); omitting profile must 400.
        missing_profile = client.delete("/api/skills", params={"name": "shared-user-skill"})
        assert missing_profile.status_code == 400, missing_profile.text
        assert (isolated_profiles["default"] / "skills" / "shared-user-skill" / "SKILL.md").is_file()

    def test_new_endpoints_require_session_auth(self, client, isolated_profiles):
        from hermes_cli.web_server import _SESSION_HEADER_NAME

        client.headers.pop(_SESSION_HEADER_NAME, None)
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch"},
        ).status_code == 401
        assert client.delete("/api/skills", params={"name": "dashboard-skill"}).status_code == 401
