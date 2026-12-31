"""GET /api/config/issues carries the startup config.yaml warnings to clients that never see stderr.

The gateway prints ``validate_config_structure`` issues to its own stderr at launch, so a Desktop or
dashboard user whose custom provider entry is missing its URL never learned the entry was ignored.
"""

import pytest


@pytest.fixture
def client(_isolate_hermes_home):
    pytest.importorskip("starlette")
    from starlette.testclient import TestClient

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


@pytest.fixture
def path(_isolate_hermes_home):
    from hermes_cli.config import get_config_path

    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_config_issues_route_reports_what_startup_prints_and_nothing_when_healthy(client, path):
    path.write_text("model:\n  default: some-model\n", encoding="utf-8")
    assert client.get("/api/config/issues").json() == {"issues": []}

    # A custom provider with no base_url is dropped at runtime; startup only said so on stderr.
    path.write_text(
        "model:\n  default: some-model\ncustom_providers:\n  - name: mine\n    model: x\n", encoding="utf-8"
    )
    issues = client.get("/api/config/issues").json()["issues"]
    assert issues and all(set(i) == {"severity", "message", "hint", "field_path", "line"} for i in issues)
    missing = next(i for i in issues if "base_url" in (i["message"] + i["hint"]))
    assert missing["field_path"] == "custom_providers[0].base_url"
    assert missing["line"] is None  # no key to point to


def test_config_issues_locate_yaml_keys_without_echoing_values(client, path, monkeypatch):
    monkeypatch.setenv("DOCTOR_TEST_SECRET", "expanded-credential")
    path.write_text(
        "# baseUrl: not a key\n'baseUrl': private-url\n"
        "model:\n  default: abc\n  api_key: private-key\n"
        "agent:\n  max_turns: wrong\n"
        "voice: {submit_mode: '${DOCTOR_TEST_SECRET}'}\n"
        "custom_providers:\n  - name: first\n    base_url: https://example.org\n"
        "  - name: second\n    base_url: null\n"
        "plugins:\n  enabled: '[\"private-plugin\"]'\n  disabled: 42\n",
        encoding="utf-8",
    )
    response = client.get("/api/config/issues")
    assert response.status_code == 200
    assert not any(secret in response.text for secret in (
        "private-url", "private-key", "expanded-credential", "DOCTOR_TEST_SECRET", "private-plugin"))
    by_path = {i["field_path"]: i for i in response.json()["issues"]}
    assert "base_url" in by_path["baseUrl"]["hint"]
    assert {key: i["line"] for key, i in by_path.items()} == {
        "baseUrl": 2, "agent.max_turns": 7, "voice.submit_mode": 8,
        "custom_providers[1].base_url": 13, "plugins.enabled": 15, "plugins.disabled": 16,
    }


def test_config_issues_syntax_mark_survives_last_good_fallback_and_repair(client, path):
    path.write_text("model: some-model\nagent: {max_turns: unlimited}\nMY_APP_KEY: ok\n", encoding="utf-8")
    assert client.get("/api/config/issues").json() == {"issues": []}
    broken = "model:\n  api_key: [do-not-echo\n  bad: }\n"
    path.write_text(broken, encoding="utf-8")
    response = client.get("/api/config/issues")
    assert response.status_code == 200
    assert "do-not-echo" not in response.text
    [issue] = response.json()["issues"]
    assert (issue["severity"], issue["field_path"], issue["line"]) == ("error", None, 3)
    assert path.read_text(encoding="utf-8") == broken
    path.write_text("", encoding="utf-8")
    assert client.get("/api/config/issues").json() == {"issues": []}


def test_config_issues_use_requested_profile_before_model_normalization(client, monkeypatch):
    from hermes_cli import profiles
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    other = home / "profiles" / "worker"
    other.mkdir(parents=True)
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: home / "profiles")
    (home / "config.yaml").write_text("model: {provider: custom}\n", encoding="utf-8")
    (other / "config.yaml").write_text(
        "# 切换账户\nmodel:\n  provider: [wrong]\n  base_url: 123\n", encoding="utf-8-sig")
    issues = client.get("/api/config/issues?profile=worker").json()["issues"]
    assert {i["field_path"]: i["line"] for i in issues} == {"model.provider": 3, "model.base_url": 4}
    assert client.get("/api/config/issues").json() == {"issues": []}


def test_config_issues_without_file_tooling_never_use_local_marks(client, path, monkeypatch):
    from hermes_cli import config, config_backend

    path.write_text("broken: [\n", encoding="utf-8")
    monkeypatch.setattr(config_backend.get_config_backend(), "supports_file_tooling", lambda: False)
    monkeypatch.setattr(config, "load_config", lambda: {"timezone": {"api_key": "private-key"}})
    response = client.get("/api/config/issues")
    assert "private-key" not in response.text
    [issue] = response.json()["issues"]
    assert issue["field_path"] == "timezone" and issue["line"] is None


def test_config_issues_use_backend_parser_for_unsupported_yaml_tags(client, path):
    path.write_text("model:\n  api_key: !unknown private-key\n", encoding="utf-8")
    response = client.get("/api/config/issues")
    assert "private-key" not in response.text
    [issue] = response.json()["issues"]
    assert (issue["severity"], issue["line"], issue["field_path"]) == ("error", 2, None)


def test_config_issues_route_answers_503_when_the_config_backend_is_down(client, monkeypatch):
    # Remote Config outage: ConfigBackendUnavailable is a SystemExit, so it must not escape the route.
    from hermes_cli import config
    from hermes_cli.config_backend import ConfigBackendUnavailable

    def unavailable():
        raise ConfigBackendUnavailable("config server unreachable")

    monkeypatch.setattr(config, "validate_config_structure", unavailable)
    response = client.get("/api/config/issues")
    assert response.status_code == 503
    assert "unreachable" in response.json()["detail"]
