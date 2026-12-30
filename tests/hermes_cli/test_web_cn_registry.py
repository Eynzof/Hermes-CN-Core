"""Desktop Skills Hub routes against a signed loopback catalog."""

import json
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from hermes_cli import profiles
from hermes_constants import get_hermes_home
from tests.tools.cn_registry_server import ROOT
from tools import skills_hub_cn_registry as cn
from tools.skills_hub import HubLockFile

pytest_plugins = ["tests.tools.cn_registry_server"]


@pytest.fixture
def client(monkeypatch):
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

    def unexpected_index():
        pytest.fail("The registry path should not fetch the overseas index")

    monkeypatch.setattr("tools.skills_hub_search._load_hermes_index", unexpected_index)
    return TestClient(app, headers={_SESSION_HEADER_NAME: _SESSION_TOKEN})


def test_sources_and_empty_query_curated_browse(registry, client):
    registry.index["entries"].extend(
        {**registry.skill, "name": f"entry-{i}", "identifier": f"cn/entry-{i}"} for i in range(105))
    registry.publish()
    response = client.get("/api/skills/hub/sources")
    assert response.status_code == 200
    body = response.json()
    assert body["sources"][0] == {
        "id": "cn-registry", "label": "中文社区技能库", "available": True, "searchable": True,
        "stale_expired": False, "count": 106, "revoked": [],
    }
    assert {s["id"] for s in body["sources"] if s["searchable"]} == {"cn-registry", "official"}
    for limit, expected in [(1, 1), (150, 100)]:
        result = client.get("/api/skills/hub/search", params={"source": "cn-registry", "limit": limit})
        assert result.status_code == 200
        data = result.json()
        assert len(data["results"]) == expected and data["source_counts"] == {"cn-registry": expected}
        first = data["results"][0]
        for key in ("title_zh", "summary_zh", "description", "category", "tags", "bundled", "version",
                    "license", "identifier", "name"):
            assert first[key] == registry.skill[key]
        assert first["source"] == "cn-registry" and first["trust_level"] == "trusted"
        assert first["stale_expired"] is False
    assert client.get("/api/skills/hub/search").json()["results"] == []
    data = client.get("/api/skills/hub/search", params={"q": "资料", "limit": 1}).json()
    assert data["results"][0]["identifier"] == "cn/sample"


def test_expired_sources_and_browse_remain_read_only(registry, client, monkeypatch):
    assert client.get("/api/skills/hub/sources").status_code == 200
    registry.errors[ROOT] = 503
    monkeypatch.setattr(cn, "time", SimpleNamespace(time=lambda: registry.now.timestamp() + 8 * 86400))
    source = client.get("/api/skills/hub/sources").json()["sources"][0]
    assert source["stale_expired"] and source["count"] == 1
    data = client.get("/api/skills/hub/search?source=cn-registry").json()
    assert data["results"][0]["stale_expired"]


def test_revocations_apply_to_requested_profile_only(registry, client, monkeypatch):
    default = get_hermes_home()
    worker = default / "profiles" / "worker"
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: default / "profiles")
    registry.configure(worker)
    registry.revoked["entries"] = [registry.rule()]
    registry.publish()
    lock = HubLockFile(worker / "skills" / ".hub" / "lock.json")
    lock.record_install("sample", "cn-registry", "cn/sample", "trusted", "safe", "local",
                        "sample", ["SKILL.md"], metadata={"content_hash": registry.skill["content_hash"]})
    response = client.get("/api/skills/hub/sources?profile=worker")
    assert response.status_code == 200
    source = response.json()["sources"][0]
    assert source["revoked"][0]["reason_zh"] == "已撤销"
    assert source["revoked"][0]["action"] == "disable"
    from hermes_yaml import safe_load

    assert "sample" in safe_load((worker / "config.yaml").read_text())["skills"]["disabled"]
    assert "sample" not in json.loads((default / "config.yaml").read_text())["skills"]["disabled"]
    state = "skills/.hub/index-cache/cn-registry-state.json"
    assert (worker / state).exists() and not (default / state).exists()
    assert lock.get_installed("sample")
    assert client.get("/api/skills/hub/search?profile=worker&source=cn-registry").status_code == 200
    assert not (default / state).exists()
