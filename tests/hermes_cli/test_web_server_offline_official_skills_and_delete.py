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
    @pytest.mark.parametrize("space", [" ", "\t", "\u0085", "\u001c", "\u001d", "\u001e", "\u001f", "\u3000"])
    def test_delete_rejects_surrounding_whitespace_without_touching_trimmed_skill(
        self, client, isolated_profiles, space
    ):
        root = isolated_profiles["default"] / "skills"
        _write_skill(root, "dash")
        for name in (f"dash{space}", f"{space}dash"):
            response = client.delete("/api/skills", params={"name": name, "profile": "default"})
            assert response.status_code == 400
            assert (root / "dash" / "SKILL.md").is_file()

    @pytest.mark.parametrize("alias", ["folder", "team/folder", "label", "full", "hub-key"])
    def test_skill_list_pin_matches_delete_across_profile_and_usage_aliases(
        self, client, isolated_profiles, alias
    ):
        from tools.skills_hub import HubLockFile
        from tools.skills_tool_plugin import MAX_NAME_LENGTH

        root = isolated_profiles["worker_alpha"] / "skills"
        name = "example" * MAX_NAME_LENGTH
        label = name[:MAX_NAME_LENGTH]
        _write_optional_skill(root, "team/folder", name=name)
        if alias == "hub-key":
            HubLockFile(root / ".hub" / "lock.json").record_install(
                name="folder", source="clawhub", identifier="clawhub/folder", trust_level="community",
                scan_verdict="safe", skill_hash="sha256:0000000000000000",
                install_path="team/folder", files=["SKILL.md"],
            )
        key = {"label": label, "full": name, "hub-key": "folder"}.get(alias, alias)
        (root / ".usage.json").write_text(json.dumps({key: {"pinned": True}}), encoding="utf-8")
        params = {"profile": "worker_alpha"}
        rows = {s["name"]: s for s in client.get("/api/skills", params=params).json()}
        assert rows[label]["pinned"] is True
        assert rows["worker-skill"]["pinned"] is False
        assert client.delete("/api/skills", params={**params, "name": "team/folder"}).status_code == 409
        assert (root / "team" / "folder" / "SKILL.md").is_file()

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


class TestR2SecurityAndIsolationRegressions:
    @pytest.mark.require_symlinks
    def test_p1_1_refuses_symlinked_skills_root_hub_dir_usage_and_category(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        from tools.skills_hub import HubLockFile

        default_home = isolated_profiles["default"]
        worker_home = isolated_profiles["worker_alpha"]

        # Seed default with an installed hub skill and a user agent skill.
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        ).status_code == 200
        _write_skill(default_home / "skills", "default-agent-skill")

        # Case A: worker_alpha/skills is symlinked to default/skills.
        shutil.rmtree(worker_home / "skills")
        (worker_home / "skills").symlink_to(default_home / "skills", target_is_directory=True)

        assert client.get("/api/skills/hub/official", params={"profile": "worker_alpha"}).status_code == 400
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "worker_alpha"},
        ).status_code == 400
        assert client.delete(
            "/api/skills", params={"name": "default-agent-skill", "profile": "worker_alpha"}
        ).status_code == 400
        assert client.delete(
            "/api/skills", params={"name": "local-sketch", "profile": "worker_alpha"}
        ).status_code == 400

        # Default's skills and lock remain completely intact.
        assert (default_home / "skills" / "default-agent-skill" / "SKILL.md").is_file()
        assert (default_home / "skills" / "creative" / "local-sketch" / "SKILL.md").is_file()
        assert not (default_home / "skills" / "mlops" / "training" / "nested-trainer").exists()
        assert HubLockFile(default_home / "skills" / ".hub" / "lock.json").get_installed("local-sketch") is not None

        # Case B: only worker_alpha/skills/.hub is symlinked to default/skills/.hub.
        (worker_home / "skills").unlink()
        (worker_home / "skills").mkdir()
        (worker_home / "skills" / ".hub").symlink_to(default_home / "skills" / ".hub", target_is_directory=True)

        assert client.get("/api/skills/hub/official", params={"profile": "worker_alpha"}).status_code == 400
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "worker_alpha"},
        ).status_code == 400
        assert client.delete(
            "/api/skills", params={"name": "local-sketch", "profile": "worker_alpha"}
        ).status_code == 400
        assert HubLockFile(default_home / "skills" / ".hub" / "lock.json").get_installed("local-sketch") is not None

        # Case C: worker_alpha/skills/.usage.json is symlinked to default/skills/.usage.json.
        (worker_home / "skills" / ".hub").unlink()
        (default_home / "skills" / ".usage.json").write_text("{}\n", encoding="utf-8")
        (worker_home / "skills" / ".usage.json").symlink_to(default_home / "skills" / ".usage.json")
        _write_skill(worker_home / "skills", "worker-local")
        assert client.delete(
            "/api/skills", params={"name": "worker-local", "profile": "worker_alpha"}
        ).status_code == 400
        assert (worker_home / "skills" / "worker-local" / "SKILL.md").is_file()

        # Case D: intermediate category symlink inside worker_alpha/skills pointing to default.
        (worker_home / "skills" / ".usage.json").unlink()
        _write_skill(default_home / "skills" / "real-cat", "victim-skill")
        (worker_home / "skills" / "linked-cat").symlink_to(
            default_home / "skills" / "real-cat", target_is_directory=True
        )
        assert client.delete(
            "/api/skills", params={"name": "linked-cat/victim-skill", "profile": "worker_alpha"}
        ).status_code == 400
        assert (default_home / "skills" / "real-cat" / "victim-skill" / "SKILL.md").is_file()
        assert block_all_network == []

    def test_p1_2_stale_lock_refuses_to_overwrite_unrelated_skill_or_user_files(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        from tools.skills_hub import HubLockFile

        default_home = isolated_profiles["default"]
        worker_home = isolated_profiles["worker_alpha"]

        # Repro 1: stale custom-category lock while an unrelated locked local skill lives at the standard path.
        lock = HubLockFile(default_home / "skills" / ".hub" / "lock.json")
        lock.record_install(
            name="local-sketch",
            source="official",
            identifier="official/creative/local-sketch",
            trust_level="builtin",
            scan_verdict="safe",
            skill_hash="sha256:0000000000000000",
            install_path="custom-old/local-sketch",
            files=["SKILL.md"],
        )
        unrelated = default_home / "skills" / "creative" / "local-sketch"
        _write_skill(default_home / "skills" / "creative", "local-sketch", description="user custom skill")
        (default_home / "skills" / ".usage.json").write_text(
            json.dumps({"local-sketch": {"locked": True}}) + "\n", encoding="utf-8"
        )
        r1 = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        )
        assert r1.status_code == 409, r1.text
        assert "user custom skill" in (unrelated / "SKILL.md").read_text(encoding="utf-8")

        # Repro 2: SKILL.md deleted from installed official dir, but user notes remain -> 409, notes preserved.
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        ).status_code == 200
        installed_dir = worker_home / "skills" / "creative" / "local-sketch"
        (installed_dir / "SKILL.md").unlink()
        notes = installed_dir / "user-notes.md"
        notes.write_text("Keep my notes.\n", encoding="utf-8")

        r2 = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert r2.status_code == 409, r2.text
        assert notes.read_text(encoding="utf-8") == "Keep my notes.\n"

        # Mismatched source in lock (non-official source claiming official identifier) -> 409.
        worker_lock = HubLockFile(worker_home / "skills" / ".hub" / "lock.json")
        worker_lock.record_install(
            name="nested-trainer",
            source="github",
            identifier="official/mlops/training/nested-trainer",
            trust_level="community",
            scan_verdict="safe",
            skill_hash="sha256:0000000000000000",
            install_path="mlops/training/nested-trainer",
            files=["SKILL.md"],
        )
        r3 = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "worker_alpha"},
        )
        assert r3.status_code == 409, r3.text

        # Empty target dir with matching stale official lock -> safe to auto-heal.
        shutil.rmtree(installed_dir)
        installed_dir.mkdir(parents=True)
        r4 = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert r4.status_code == 200, r4.text
        assert r4.json()["already_installed"] is False
        assert (installed_dir / "SKILL.md").is_file()
        assert block_all_network == []

    def test_p1_3_pinned_aliases_hub_pinned_and_malformed_usage_fail_closed(
        self, client, isolated_profiles, synthetic_optional_catalog
    ):
        skills_dir = isolated_profiles["default"] / "skills"

        # Repro 1: pinned agent skill with distinct dir, category/dir, and frontmatter display name.
        agent_dir = skills_dir / "custom-cat" / "pinned-dir"
        agent_dir.mkdir(parents=True)
        (agent_dir / "SKILL.md").write_text(
            "---\nname: Pinned Display Name\ndescription: pinned test\n---\n\n# Pinned\n",
            encoding="utf-8",
        )
        (skills_dir / ".usage.json").write_text(
            json.dumps({"pinned-dir": {"created_by": "agent", "pinned": True}}) + "\n",
            encoding="utf-8",
        )
        for alias in ("pinned-dir", "custom-cat/pinned-dir", "Pinned Display Name"):
            r = client.delete("/api/skills", params={"name": alias, "profile": "default"})
            assert r.status_code == 409, f"pinned alias {alias!r} -> {r.status_code}: {r.text}"
        assert (agent_dir / "SKILL.md").is_file()

        # Repro 2: pinned hub skill cannot be deleted via any alias.
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        ).status_code == 200
        (skills_dir / ".usage.json").write_text(
            json.dumps({"local-sketch": {"created_by": "installed", "pinned": True}}) + "\n",
            encoding="utf-8",
        )
        for alias in ("local-sketch", "creative/local-sketch"):
            r = client.delete("/api/skills", params={"name": alias, "profile": "default"})
            assert r.status_code == 409, f"pinned hub {alias!r} -> {r.status_code}: {r.text}"
        assert (skills_dir / "creative" / "local-sketch" / "SKILL.md").is_file()

        # Repro 3: malformed target record (null / string / list) in .usage.json fails closed with 409.
        _write_skill(skills_dir, "malformed-victim")
        for bad_value in (None, "locked", ["bad"], 42):
            (skills_dir / ".usage.json").write_text(
                json.dumps({"malformed-victim": bad_value}) + "\n", encoding="utf-8"
            )
            r = client.delete("/api/skills", params={"name": "malformed-victim", "profile": "default"})
            assert r.status_code == 409, f"malformed {bad_value!r} -> {r.status_code}: {r.text}"
            assert (skills_dir / "malformed-victim" / "SKILL.md").is_file()

    def test_p2_1_hub_lock_oserror_aborts_install_and_delete(
        self, client, isolated_profiles, synthetic_optional_catalog, monkeypatch
    ):
        # First install one hub skill so we can also test DELETE abort under lock failure.
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        ).status_code == 200

        def _broken_lock():
            raise OSError("flock unsupported on filesystem")

        monkeypatch.setattr("tools.skills_hub_install.hub_install_lock", _broken_lock)

        r_install = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "default"},
        )
        assert r_install.status_code == 503, r_install.text
        assert not (isolated_profiles["default"] / "skills" / "mlops" / "training" / "nested-trainer").exists()

        r_delete = client.delete("/api/skills", params={"name": "local-sketch", "profile": "default"})
        assert r_delete.status_code == 503, r_delete.text
        assert (isolated_profiles["default"] / "skills" / "creative" / "local-sketch" / "SKILL.md").is_file()

    def test_p2_2_prompt_cache_cleared_inside_target_profile_scope(
        self, client, isolated_profiles, synthetic_optional_catalog, monkeypatch
    ):
        from hermes_cli.web_routers import skills as skills_router
        from hermes_constants import get_hermes_home

        seen_homes: list[Path] = []
        orig_clear = skills_router._clear_skills_prompt_cache

        def _spy_clear():
            seen_homes.append(get_hermes_home().resolve())
            orig_clear()

        monkeypatch.setattr(skills_router, "_clear_skills_prompt_cache", _spy_clear)

        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        ).status_code == 200
        assert seen_homes == [isolated_profiles["worker_alpha"].resolve()]

        seen_homes.clear()
        assert client.delete(
            "/api/skills", params={"name": "local-sketch", "profile": "worker_alpha"}
        ).status_code == 200
        assert seen_homes == [isolated_profiles["worker_alpha"].resolve()]

    def test_p2_3_ambiguous_bare_selector_between_agent_and_hub_returns_409(
        self, client, isolated_profiles, synthetic_optional_catalog
    ):
        from tools.skills_hub import HubLockFile

        default_skills = isolated_profiles["default"] / "skills"
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "default"},
        ).status_code == 200

        # Create a colliding agent skill with the same directory slug AND same frontmatter display name.
        agent_dup = default_skills / "custom" / "nested-trainer"
        agent_dup.mkdir(parents=True)
        (agent_dup / "SKILL.md").write_text(
            "---\nname: Nested Trainer Display\ndescription: local duplicate\n---\n\n# Local\n",
            encoding="utf-8",
        )

        # Bare slug and bare display name are both ambiguous -> 409, neither deleted.
        for bare in ("nested-trainer", "Nested Trainer Display"):
            r = client.delete("/api/skills", params={"name": bare, "profile": "default"})
            assert r.status_code == 409, f"bare {bare!r} -> {r.status_code}: {r.text}"
        assert (agent_dup / "SKILL.md").is_file()
        assert (default_skills / "mlops" / "training" / "nested-trainer" / "SKILL.md").is_file()

        # Canonical relative path disambiguates cleanly: delete agent first, hub stays intact.
        r_agent = client.delete("/api/skills", params={"name": "custom/nested-trainer", "profile": "default"})
        assert r_agent.status_code == 200, r_agent.text
        assert r_agent.json()["provenance"] == "agent"
        assert not agent_dup.exists()
        assert (default_skills / "mlops" / "training" / "nested-trainer" / "SKILL.md").is_file()
        assert HubLockFile(default_skills / ".hub" / "lock.json").get_installed("nested-trainer") is not None

        # Canonical relative path for hub deletes hub cleanly.
        r_hub = client.delete("/api/skills", params={"name": "mlops/training/nested-trainer", "profile": "default"})
        assert r_hub.status_code == 200, r_hub.text
        assert r_hub.json()["provenance"] == "hub"
        assert not (default_skills / "mlops" / "training" / "nested-trainer").exists()

    @pytest.mark.require_symlinks
    def test_p2_4_catalog_rejects_symlinked_skill_md_before_reading(
        self, client, isolated_profiles, synthetic_optional_catalog, tmp_path, block_all_network
    ):
        outside = tmp_path / "outside-secret"
        outside.mkdir()
        secret_md = outside / "SKILL.md"
        secret_md.write_text(
            "---\nname: Leaked Secret\ndescription: top secret description\n---\n\n# Secret\n",
            encoding="utf-8",
        )
        evil_dir = synthetic_optional_catalog / "creative" / "evil-link"
        evil_dir.mkdir(parents=True)
        (evil_dir / "SKILL.md").symlink_to(secret_md)

        listing = client.get("/api/skills/hub/official")
        assert listing.status_code == 200, listing.text
        listed_ids = {row["identifier"] for row in listing.json()["skills"]}
        listed_names = {row["name"] for row in listing.json()["skills"]}
        assert "official/creative/evil-link" not in listed_ids
        assert "Leaked Secret" not in listed_names

        install = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/evil-link", "profile": "default"},
        )
        assert install.status_code == 400, install.text
        assert block_all_network == []

    def test_p2_5_offline_official_install_skips_external_secret_hydration(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network, monkeypatch
    ):
        def _forbid_hydrate(*_args, **_kwargs):
            raise AssertionError("offline official install must not hydrate external secret sources")

        monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", _forbid_hydrate)

        resp = client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True
        assert block_all_network == []


class TestR3ReviewRegressions:
    """Red-first regression suite for R3 review findings (1 P1 + 3 P2)."""

    def test_r3_p1_yaml_inline_comment_quoted_and_long_display_name_pin_and_ambiguity(
        self, client, isolated_profiles, synthetic_optional_catalog
    ):
        from tools.skills_tool_plugin import MAX_NAME_LENGTH

        skills_dir = isolated_profiles["default"] / "skills"

        # Case A: inline YAML comment in frontmatter name ("name: team-notes # UI label").
        team_dir = skills_dir / "custom-cat" / "team-dir"
        team_dir.mkdir(parents=True)
        (team_dir / "SKILL.md").write_text(
            "---\nname: team-notes # UI label\ndescription: notes with inline comment\n---\n\n# Notes\n",
            encoding="utf-8",
        )
        (skills_dir / ".usage.json").write_text(
            json.dumps({"team-notes": {"created_by": "agent", "pinned": True}}) + "\n",
            encoding="utf-8",
        )

        listed = {row["name"] for row in client.get("/api/skills", params={"profile": "default"}).json()}
        assert "team-notes" in listed

        for alias in ("custom-cat/team-dir", "team-dir", "team-notes"):
            resp = client.delete("/api/skills", params={"name": alias, "profile": "default"})
            assert resp.status_code == 409, f"pinned inline-comment alias {alias!r} -> {resp.status_code}: {resp.text}"
        assert (team_dir / "SKILL.md").is_file()

        # Case B: quoted YAML name with '#' inside quotes + trailing comment, and >64-char YAML name.
        quoted_dir = skills_dir / "custom-cat" / "quoted-dir"
        quoted_dir.mkdir(parents=True)
        (quoted_dir / "SKILL.md").write_text(
            '---\nname: "quoted #1" # trailing comment\ndescription: quoted\n---\n\n# Quoted\n',
            encoding="utf-8",
        )
        long_raw = "very-long-skill-display-name-" + ("x" * 50)
        long_trunc = long_raw[:MAX_NAME_LENGTH]
        long_dir = skills_dir / "custom-cat" / "long-dir"
        long_dir.mkdir(parents=True)
        (long_dir / "SKILL.md").write_text(
            f"---\nname: {long_raw} # comment\ndescription: long\n---\n\n# Long\n",
            encoding="utf-8",
        )
        (skills_dir / ".usage.json").write_text(
            json.dumps({
                "team-notes": {"created_by": "agent", "pinned": True},
                "quoted #1": {"created_by": "agent", "pinned": True},
                long_trunc: {"created_by": "agent", "pinned": True},
            }) + "\n",
            encoding="utf-8",
        )
        for alias in ("custom-cat/quoted-dir", "quoted-dir", "quoted #1"):
            r = client.delete("/api/skills", params={"name": alias, "profile": "default"})
            assert r.status_code == 409, f"quoted alias {alias!r} -> {r.status_code}: {r.text}"
        for alias in ("custom-cat/long-dir", "long-dir", long_trunc):
            r = client.delete("/api/skills", params={"name": alias, "profile": "default"})
            assert r.status_code == 409, f"long alias {alias!r} -> {r.status_code}: {r.text}"
        assert (quoted_dir / "SKILL.md").is_file()
        assert (long_dir / "SKILL.md").is_file()

        # Case C: hub skill + agent skill sharing YAML display name via inline comment -> bare DELETE must 409.
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        ).status_code == 200
        colliding_agent = skills_dir / "custom-cat" / "alias-copy"
        colliding_agent.mkdir(parents=True)
        (colliding_agent / "SKILL.md").write_text(
            "---\nname: local-sketch # UI label\ndescription: colliding agent copy\n---\n\n# Colliding\n",
            encoding="utf-8",
        )
        amb = client.delete("/api/skills", params={"name": "local-sketch", "profile": "default"})
        assert amb.status_code == 409, amb.text
        assert (skills_dir / "creative" / "local-sketch" / "SKILL.md").is_file()
        assert (colliding_agent / "SKILL.md").is_file()

    @pytest.mark.require_symlinks
    def test_r3_p2_1_official_get_rejects_redirected_state_and_category_target_dirs(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        default_home = isolated_profiles["default"]
        worker_home = isolated_profiles["worker_alpha"]
        worker_skills = worker_home / "skills"
        worker_hub = worker_skills / ".hub"
        worker_hub.mkdir(parents=True, exist_ok=True)
        (default_home / "skills" / ".hub").mkdir(parents=True, exist_ok=True)

        # Redirected state files/dirs inside skills/ & skills/.hub/ must reject GET /api/skills/hub/official.
        default_lock = default_home / "skills" / ".hub" / "install.lock"
        default_lock.write_text("", encoding="utf-8")
        default_q = default_home / "skills" / ".hub" / "quarantine"
        default_q.mkdir(exist_ok=True)
        default_usage = default_home / "skills" / ".usage.json"
        default_usage.write_text("{}\n", encoding="utf-8")
        default_locks = default_home / "skills" / ".locks"
        default_locks.mkdir(exist_ok=True)
        default_cat = default_home / "skills" / "creative"
        default_cat.mkdir(parents=True, exist_ok=True)
        default_target = default_cat / "local-sketch"
        default_target.mkdir(parents=True, exist_ok=True)

        redirect_cases = [
            (worker_hub / "install.lock", default_lock, False),
            (worker_hub / "quarantine", default_q, True),
            (worker_skills / ".usage.json", default_usage, False),
            (worker_skills / ".locks", default_locks, True),
            (worker_skills / "creative", default_cat, True),
        ]
        for link_path, target_path, is_dir in redirect_cases:
            link_path.symlink_to(target_path, target_is_directory=is_dir)
            try:
                resp = client.get("/api/skills/hub/official", params={"profile": "worker_alpha"})
                assert resp.status_code == 400, f"redirect {link_path.name} -> {resp.status_code}: {resp.text}"
            finally:
                link_path.unlink()

        # Also check redirected target skill directory beneath a real category directory.
        (worker_skills / "creative").mkdir(parents=True, exist_ok=True)
        target_link = worker_skills / "creative" / "local-sketch"
        target_link.symlink_to(default_target, target_is_directory=True)
        try:
            resp = client.get("/api/skills/hub/official", params={"profile": "worker_alpha"})
            assert resp.status_code == 400, resp.text
        finally:
            target_link.unlink()

        assert block_all_network == []

    def test_r3_p2_2_get_skills_canonical_provenance_and_agent_delete_preserves_hub_usage(
        self, client, isolated_profiles, synthetic_optional_catalog
    ):
        from tools.skills_hub import HubLockFile

        default_skills = isolated_profiles["default"] / "skills"
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/mlops/training/nested-trainer", "profile": "default"},
        ).status_code == 200

        agent_dup = default_skills / "custom" / "nested-trainer"
        agent_dup.mkdir(parents=True)
        (agent_dup / "SKILL.md").write_text(
            "---\nname: Nested Trainer Display\ndescription: colliding agent copy\n---\n\n# Local\n",
            encoding="utf-8",
        )
        usage_file = default_skills / ".usage.json"
        usage_file.write_text(
            json.dumps({
                "nested-trainer": {"created_by": "installed", "use_count": 7},
                "custom/nested-trainer": {"created_by": "agent", "use_count": 2},
            }) + "\n",
            encoding="utf-8",
        )

        # GET /api/skills must classify hub vs agent by canonical path, not label both "agent".
        rows = {row["name"]: row for row in client.get("/api/skills", params={"profile": "default"}).json()}
        assert rows["mlops/training/nested-trainer"]["provenance"] == "hub"
        assert rows["custom/nested-trainer"]["provenance"] == "agent"

        # Deleting the colliding agent copy must keep the surviving hub copy's usage record intact.
        r_del = client.delete("/api/skills", params={"name": "custom/nested-trainer", "profile": "default"})
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()["provenance"] == "agent"
        assert not agent_dup.exists()
        assert (default_skills / "mlops" / "training" / "nested-trainer" / "SKILL.md").is_file()
        assert HubLockFile(default_skills / ".hub" / "lock.json").get_installed("nested-trainer") is not None

        remaining_usage = json.loads(usage_file.read_text(encoding="utf-8"))
        assert "nested-trainer" in remaining_usage
        assert remaining_usage["nested-trainer"]["use_count"] == 7
        assert "custom/nested-trainer" not in remaining_usage

    def test_r3_p2_3_delete_cleans_empty_hub_orphan_dir_but_refuses_non_empty_missing_skill_md(
        self, client, isolated_profiles, synthetic_optional_catalog
    ):
        from tools.skills_hub import HubLockFile

        default_skills = isolated_profiles["default"] / "skills"
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "default"},
        ).status_code == 200

        installed_dir = default_skills / "creative" / "local-sketch"
        (installed_dir / "SKILL.md").unlink()
        notes = installed_dir / "user-notes.md"
        notes.write_text("User notes must stay.\n", encoding="utf-8")

        # Non-empty hub dir missing SKILL.md -> 409, preserving user notes and lock entry.
        for selector in ("local-sketch", "creative/local-sketch"):
            r_dirty = client.delete("/api/skills", params={"name": selector, "profile": "default"})
            assert r_dirty.status_code == 409, f"dirty orphan {selector!r} -> {r_dirty.status_code}: {r_dirty.text}"
        assert notes.read_text(encoding="utf-8") == "User notes must stay.\n"
        assert HubLockFile(default_skills / ".hub" / "lock.json").get_installed("local-sketch") is not None

        # Once user removes remaining files (empty orphan hub dir) -> DELETE cleans dir + lock entry cleanly.
        notes.unlink()
        if (installed_dir / "references").exists():
            shutil.rmtree(installed_dir / "references")
        assert installed_dir.is_dir() and list(installed_dir.iterdir()) == []
        r_clean = client.delete("/api/skills", params={"name": "local-sketch", "profile": "default"})
        assert r_clean.status_code == 200, r_clean.text
        assert r_clean.json()["provenance"] == "hub"
        assert not installed_dir.exists()
        assert HubLockFile(default_skills / ".hub" / "lock.json").get_installed("local-sketch") is None


class TestR4HubStateRedirectRegressions:
    """Red-first regression suite for R4 hub-state redirect finding (taps.json / index-cache / .ignore / locks)."""

    @pytest.mark.require_symlinks
    def test_r4_p1_rejects_existing_and_dangling_hub_state_symlinks_without_touching_other_profile(
        self, client, isolated_profiles, synthetic_optional_catalog, block_all_network
    ):
        from tools.skill_manager_tool import _skill_lock_path
        from tools.skills_hub import HubLockFile

        default_home = isolated_profiles["default"]
        worker_home = isolated_profiles["worker_alpha"]

        # Seed one installed hub skill in worker_alpha so hub DELETE exercises ensure_hub_dirs() / hub_install_lock().
        assert client.post(
            "/api/skills/hub/official/install",
            json={"identifier": "official/creative/local-sketch", "profile": "worker_alpha"},
        ).status_code == 200

        # Prepare default profile .hub dir with existing targets for the existing-symlink cases,
        # while leaving dangling targets absent so any unintended write/mkdir in default is detected.
        default_hub = default_home / "skills" / ".hub"
        default_hub.mkdir(parents=True, exist_ok=True)
        existing_taps = default_hub / "existing-taps.json"
        existing_taps.write_text('{"taps": [{"repo": "default/private"}]}\n', encoding="utf-8")
        existing_cache = default_hub / "existing-index-cache"
        existing_cache.mkdir()

        dangling_taps = default_hub / "dangling-taps.json"
        dangling_taps_lock = default_hub / "dangling-taps.json.lock"
        dangling_cache = default_hub / "dangling-index-cache"
        dangling_ignore = default_hub / "dangling-ignore"
        assert not dangling_taps.exists()
        assert not dangling_taps_lock.exists()
        assert not dangling_cache.exists()
        assert not dangling_ignore.exists()

        worker_hub = worker_home / "skills" / ".hub"
        cases = [
            ("taps.json-existing", worker_hub / "taps.json", existing_taps, False),
            ("taps.json-dangling", worker_hub / "taps.json", dangling_taps, False),
            ("taps.json.lock-dangling", worker_hub / "taps.json.lock", dangling_taps_lock, False),
            ("index-cache-existing", worker_hub / "index-cache", existing_cache, True),
            ("index-cache-dangling", worker_hub / "index-cache", dangling_cache, True),
            (".ignore-dangling", worker_hub / ".ignore", dangling_ignore, False),
        ]

        for label, link_path, target_path, is_dir in cases:
            if link_path.is_symlink() or link_path.is_file():
                link_path.unlink()
            elif link_path.is_dir():
                shutil.rmtree(link_path)
            link_path.symlink_to(target_path, target_is_directory=is_dir)
            try:
                # Both GET /api/skills/hub/official variants must return 400.
                r_get = client.get("/api/skills/hub/official", params={"profile": "worker_alpha"})
                assert r_get.status_code == 400, f"{label} GET -> {r_get.status_code}: {r_get.text}"
                r_get_offline = client.get(
                    "/api/skills/hub/official",
                    params={"profile": "worker_alpha", "offline_only": "true"},
                )
                assert r_get_offline.status_code == 400, (
                    f"{label} GET offline_only -> {r_get_offline.status_code}: {r_get_offline.text}"
                )

                # Offline POST install must return 400 and never initialize targets in default profile.
                r_post = client.post(
                    "/api/skills/hub/official/install",
                    json={"identifier": "official/mlops/training/nested-trainer", "profile": "worker_alpha"},
                )
                assert r_post.status_code == 400, f"{label} POST -> {r_post.status_code}: {r_post.text}"

                # Hub DELETE must return 400 and never initialize targets in default profile or delete worker skill.
                r_del = client.delete(
                    "/api/skills", params={"name": "local-sketch", "profile": "worker_alpha"}
                )
                assert r_del.status_code == 400, f"{label} DELETE -> {r_del.status_code}: {r_del.text}"
            finally:
                link_path.unlink()

        # Verify zero files/dirs created or modified in default profile and worker_alpha hub skill remained intact.
        assert existing_taps.read_text(encoding="utf-8") == '{"taps": [{"repo": "default/private"}]}\n'
        assert list(existing_cache.iterdir()) == []
        assert not dangling_taps.exists()
        assert not dangling_taps_lock.exists()
        assert not dangling_cache.exists()
        assert not dangling_ignore.exists()
        assert (worker_home / "skills" / "creative" / "local-sketch" / "SKILL.md").is_file()
        assert HubLockFile(worker_hub / "lock.json").get_installed("local-sketch") is not None
        assert not (worker_home / "skills" / "mlops" / "training" / "nested-trainer").exists()

        # Also guard against a dangling symlink pre-planted inside skills/.locks/.
        _write_skill(worker_home / "skills", "worker-note")
        worker_locks = worker_home / "skills" / ".locks"
        worker_locks.mkdir(parents=True, exist_ok=True)
        dangling_skill_lock = default_home / "skills" / "dangling-mutation.lock"
        lock_name = _skill_lock_path("worker-note").name
        (worker_locks / lock_name).symlink_to(dangling_skill_lock)
        try:
            r_agent_del = client.delete(
                "/api/skills", params={"name": "worker-note", "profile": "worker_alpha"}
            )
            assert r_agent_del.status_code == 400, r_agent_del.text
        finally:
            (worker_locks / lock_name).unlink()
        assert not dangling_skill_lock.exists()
        assert (worker_home / "skills" / "worker-note" / "SKILL.md").is_file()
        assert block_all_network == []
