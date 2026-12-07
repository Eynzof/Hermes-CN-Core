"""[CN-fork] P-113: Copilot tokens are auto-discovered only when Copilot is explicitly configured."""

import pytest

from agent import credential_pool as cp


@pytest.fixture
def copilot_env(monkeypatch):
    import hermes_cli.auth as auth
    import hermes_cli.copilot_auth as ca

    calls = {"resolve": 0, "exchange": 0}

    def _resolve():
        calls["resolve"] += 1
        return "ghu_raw", "gh auth token"

    def _exchange(token):
        calls["exchange"] += 1
        return "tid=jwt", None

    monkeypatch.setattr(auth, "is_source_suppressed", lambda *a, **k: False)
    monkeypatch.setattr(ca, "resolve_copilot_token", _resolve)
    monkeypatch.setattr(ca, "get_copilot_api_token", _exchange)
    return calls


def test_not_configured_skips_gh_cli_and_exchange(copilot_env, monkeypatch):
    import hermes_cli.auth as auth

    monkeypatch.setattr(auth, "is_provider_explicitly_configured", lambda p: False)
    entries = []
    changed, active = cp._seed_from_singletons("copilot", entries)
    assert (changed, active, entries) == (False, set(), [])
    assert copilot_env == {"resolve": 0, "exchange": 0}  # no `gh auth token`, no network


def test_explicitly_configured_still_seeds(copilot_env, monkeypatch):
    import hermes_cli.auth as auth

    seen = []
    monkeypatch.setattr(auth, "is_provider_explicitly_configured", lambda p: seen.append(p) or True)
    monkeypatch.setattr(cp, "_upsert_entry", lambda *a, **k: True)
    changed, active = cp._seed_from_singletons("copilot", [])
    assert seen == ["copilot"]
    assert active == {"gh_cli"} and changed is True
    assert copilot_env == {"resolve": 1, "exchange": 1}


def test_model_provider_copilot_counts_as_explicit(monkeypatch):
    import hermes_cli.auth as auth
    import hermes_cli.config as config

    monkeypatch.setattr(auth, "_load_auth_store", lambda: {})
    monkeypatch.setattr(config, "load_config", lambda: {"model": {"provider": "copilot"}})
    for v in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    assert auth.is_provider_explicitly_configured("copilot") is True
    monkeypatch.setattr(config, "load_config", lambda: {"model": {"provider": "custom:relay"}})
    assert auth.is_provider_explicitly_configured("copilot") is False
