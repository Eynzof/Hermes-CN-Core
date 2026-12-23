"""``PUT /api/skills/bundled``: all built-in skills off in one write, restorable, and still off after a sync."""

import pytest

from tests.hermes_cli.test_web_server_skills_profiles import _load_cfg, _write_skill

# The sibling's fixtures: `isolated_profiles` and `client`.
pytest_plugins = ["tests.hermes_cli.test_web_server_skills_profiles"]

BUNDLED = ("hermes-agent", "pdf", "maps", "arxiv")


@pytest.fixture
def homes(isolated_profiles):
    for home in isolated_profiles.values():
        for name in BUNDLED:
            _write_skill(home / "skills", name)
        _write_skill(home / "skills", "mine")
        (home / "skills" / ".bundled_manifest").write_text("".join(f"{n}:h\n" for n in BUNDLED), encoding="utf-8")
    return isolated_profiles


def _put(client, **body):
    return client.put("/api/skills/bundled", json=body)


def _enabled(client, **params):
    return {s["name"] for s in client.get("/api/skills", params=params).json() if s["enabled"]}


def test_off_then_restore_keeps_what_was_disabled_before(client, homes):
    client.put("/api/skills/toggle", json={"name": "maps", "enabled": False})
    client.put("/api/skills/toggle", json={"name": "mine", "enabled": False})
    before = _enabled(client)

    status = _put(client, action="off").json()
    assert (status["off"], status["total"], status["enabled"]) == (True, 4, 1)
    assert status["restore_disabled"] == ["maps"] and status["essential"] == ["hermes-agent"]
    assert _enabled(client) & set(BUNDLED) == {"hermes-agent"}
    assert _put(client, action="off").json()["restore_disabled"] == ["maps"]  # pressing twice keeps the snapshot

    assert _put(client, action="restore").json()["off"] is False
    assert _enabled(client) == before
    assert _put(client, action="restore").status_code == 400


def test_the_users_own_skills_are_never_touched(client, homes):
    _put(client, action="off")
    assert "mine" in _enabled(client)
    client.put("/api/skills/toggle", json={"name": "mine", "enabled": False})
    _put(client, action="on")
    assert "mine" not in _enabled(client) and set(BUNDLED) <= _enabled(client)
    assert _put(client, action="disable", names=["pdf", "mine"]).status_code == 400
    assert "pdf" in _enabled(client)


def test_one_category_is_one_write(client, homes, monkeypatch):
    from hermes_cli import skills_config
    writes, real = [], skills_config.save_config
    monkeypatch.setattr(skills_config, "save_config", lambda c, *a, **k: (writes.append(1), real(c, *a, **k)))
    assert _put(client, action="disable", names=["pdf", "arxiv"]).json()["off"] is False
    assert writes == [1]
    assert _enabled(client) & set(BUNDLED) == {"hermes-agent", "maps"}
    _put(client, action="enable", names=["arxiv"])
    assert "arxiv" in _enabled(client)


def test_only_the_named_profile_changes(client, homes):
    assert _put(client, action="off", profile="worker_alpha").json()["off"]
    assert _load_cfg(homes["worker_alpha"])["skills"]["disabled"] == ["arxiv", "maps", "pdf"]
    assert "disabled" not in (_load_cfg(homes["default"]).get("skills") or {})
    assert client.get("/api/skills/bundled").json()["off"] is False
    assert client.get("/api/skills/bundled", params={"profile": "worker_alpha"}).json()["off"] is True


@pytest.mark.parametrize("action", ["", "nope"])
def test_unknown_action_is_refused(client, homes, action):
    assert _put(client, action=action).status_code == 400


def _sync(home, bundled_dir):
    from unittest.mock import patch
    from tools.skills_sync import sync_skills
    with patch("tools.skills_sync._get_bundled_dir", return_value=bundled_dir), \
            patch("tools.skills_sync.SKILLS_DIR", home / "skills"), \
            patch("tools.skills_sync.MANIFEST_FILE", home / "skills" / ".bundled_manifest"):
        return sync_skills(quiet=True)


def test_a_built_in_added_by_an_update_arrives_switched_off(client, homes, tmp_path):
    bundled = tmp_path / "bundled"
    for name in (*BUNDLED, "brand-new"):
        _write_skill(bundled, name)
    _put(client, action="off")
    client.put("/api/skills/toggle", json={"name": "pdf", "enabled": True})  # the user wants this one after all
    assert "brand-new" in _sync(homes["default"], bundled)["copied"]
    assert _enabled(client) & {*BUNDLED, "brand-new"} == {"hermes-agent", "pdf"}

    _put(client, action="restore")  # it was never disabled by hand, so restoring switches it on
    assert "brand-new" in _enabled(client)
    _write_skill(bundled, "later")
    _sync(homes["default"], bundled)
    assert "later" in _enabled(client)
