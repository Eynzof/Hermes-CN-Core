"""[CN-fork] P-200 regression tests: 3 locked system core skills cannot be disabled."""

from __future__ import annotations

import pytest

from tests.hermes_cli.test_web_server_skills_profiles import _load_cfg, _write_skill

# Reuse sibling's fixtures: `isolated_profiles` and `client`.
pytest_plugins = ["tests.hermes_cli.test_web_server_skills_profiles"]

REQUIRED = ("artifacts", "hermes-agent", "hermes-agent-skill-authoring")
BUNDLED = (*REQUIRED, "pdf", "maps")


@pytest.fixture
def homes(isolated_profiles):
    for home in isolated_profiles.values():
        for name in BUNDLED:
            _write_skill(home / "skills", name)
        _write_skill(home / "skills", "mine")
        (home / "skills" / ".bundled_manifest").write_text(
            "".join(f"{n}:h\n" for n in BUNDLED),
            encoding="utf-8",
        )
    return isolated_profiles


def test_required_constant_matches_essential_alias():
    from agent.skill_utils import ESSENTIAL_SKILLS, REQUIRED_BUNDLED_SKILLS

    assert REQUIRED_BUNDLED_SKILLS == frozenset(REQUIRED)
    assert ESSENTIAL_SKILLS == REQUIRED_BUNDLED_SKILLS


def test_legacy_config_disabled_entries_are_stripped_across_loaders(tmp_path, monkeypatch):
    from agent.skill_utils import get_disabled_skill_names
    from hermes_cli.skills_config import get_disabled_skills, save_disabled_skills
    import tools.skills_tool as st

    (tmp_path / "config.yaml").write_text(
        "skills:\n"
        "  disabled:\n"
        "    - artifacts\n"
        "    - hermes-agent\n"
        "    - hermes-agent-skill-authoring\n"
        "    - autonomous-ai-agents/hermes-agent\n"
        "    - maps\n"
        "  platform_disabled:\n"
        "    telegram:\n"
        "      - artifacts\n"
        "      - pdf\n",
        encoding="utf-8",
    )
    for name in (*REQUIRED, "maps"):
        _write_skill(tmp_path / "skills", name)

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PLATFORM", raising=False)
    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    monkeypatch.setattr(st, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr("agent.skill_utils.get_external_skills_dirs", list)

    raw_cfg = {
        "skills": {
            "disabled": [*REQUIRED, "autonomous-ai-agents/hermes-agent", "maps"],
            "platform_disabled": {"telegram": ["artifacts", "pdf"]},
        }
    }
    assert get_disabled_skills(raw_cfg) == {"maps"}
    assert get_disabled_skills(raw_cfg, platform="telegram") == {"maps", "pdf"}
    assert get_disabled_skill_names() == {"maps"}
    assert get_disabled_skill_names(platform="telegram") == {"maps", "pdf"}

    for req in REQUIRED:
        assert st._is_skill_disabled(req) is False
        assert st._is_skill_disabled(req, platform="telegram") is False
    assert st._is_skill_disabled("autonomous-ai-agents/hermes-agent") is False
    assert st._is_skill_disabled("maps") is True
    assert st._is_skill_disabled("pdf", platform="telegram") is True

    visible = {s["name"] for s in st.find_all_skills()}
    assert set(REQUIRED) <= visible
    assert "maps" not in visible

    cfg_to_save = {}
    save_disabled_skills(cfg_to_save, {*REQUIRED, "maps"})
    assert cfg_to_save["skills"]["disabled"] == ["maps"]


def test_api_skills_exposes_required_flag_and_ignores_legacy_disabled(client, homes):
    (homes["default"] / "config.yaml").write_text(
        "skills:\n"
        "  disabled:\n"
        "    - artifacts\n"
        "    - hermes-agent\n"
        "    - hermes-agent-skill-authoring\n"
        "    - maps\n",
        encoding="utf-8",
    )
    rows = {row["name"]: row for row in client.get("/api/skills").json()}
    for name in REQUIRED:
        assert rows[name]["required"] is True
        assert rows[name]["enabled"] is True
    assert rows["maps"]["required"] is False
    assert rows["maps"]["enabled"] is False
    assert rows["pdf"]["required"] is False
    assert rows["pdf"]["enabled"] is True
    assert rows["mine"]["required"] is False


@pytest.mark.parametrize("name", [*REQUIRED, "autonomous-ai-agents/hermes-agent"])
def test_toggle_api_rejects_disabling_required_skills(client, homes, name):
    resp = client.put("/api/skills/toggle", json={"name": name, "enabled": False})
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert isinstance(detail, dict)
    assert detail["code"] == "required_skill_locked"
    assert detail["skill"] == name
    assert "系统必选技能" in detail["message"]

    cfg = _load_cfg(homes["default"])
    disabled = (cfg.get("skills") or {}).get("disabled") or []
    assert name not in disabled
    assert name.rsplit("/", 1)[-1] not in disabled


def test_toggle_api_still_allows_enabling_required_and_toggling_regular(client, homes):
    assert client.put("/api/skills/toggle", json={"name": "artifacts", "enabled": True}).status_code == 200
    assert client.put("/api/skills/toggle", json={"name": "maps", "enabled": False}).status_code == 200
    assert _load_cfg(homes["default"])["skills"]["disabled"] == ["maps"]


def test_bundled_bulk_disable_and_sync_always_skip_required_skills(client, homes):
    from hermes_cli.bundled_skills_switch import keep_new_bundled_off

    status = client.put("/api/skills/bundled", json={"action": "off"}).json()
    assert status["off"] is True
    assert status["total"] == len(BUNDLED)
    assert status["enabled"] == len(REQUIRED)
    assert status["essential"] == sorted(REQUIRED)
    assert _load_cfg(homes["default"])["skills"]["disabled"] == ["maps", "pdf"]

    # Re-enable all, then category bulk-disable a mix containing required + optional built-ins.
    client.put("/api/skills/bundled", json={"action": "on"})
    mixed = client.put(
        "/api/skills/bundled",
        json={"action": "disable", "names": ["artifacts", "hermes-agent-skill-authoring", "pdf"]},
    ).json()
    assert mixed["enabled"] == len(BUNDLED) - 1
    assert _load_cfg(homes["default"])["skills"]["disabled"] == ["pdf"]

    # When switched off, syncing a required skill alongside a new optional built-in only disables the optional one.
    client.put("/api/skills/bundled", json={"action": "off"})
    newly_disabled = keep_new_bundled_off(["artifacts", "hermes-agent-skill-authoring", "brand-new"])
    assert newly_disabled == ["brand-new"]
    assert "artifacts" not in _load_cfg(homes["default"])["skills"]["disabled"]
    assert "hermes-agent-skill-authoring" not in _load_cfg(homes["default"])["skills"]["disabled"]
