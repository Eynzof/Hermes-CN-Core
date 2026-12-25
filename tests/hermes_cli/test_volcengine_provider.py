"""Behavior contracts for Volcengine Ark provider plugin (#176 / P-173)."""
from __future__ import annotations

import pytest


@pytest.fixture
def volcengine_profile():
    """Resolve the registered Volcengine profile through the real discovery path."""
    import providers

    profile = providers.get_provider_profile("volcengine")
    assert profile is not None, "volcengine provider profile must be registered"
    return profile


def test_profile_declares_ark_endpoint_and_env(volcengine_profile):
    assert "ARK_API_KEY" in volcengine_profile.env_vars
    assert volcengine_profile.base_url == "https://ark.cn-beijing.volces.com/api/v3"


def test_aliases_resolve_to_volcengine(volcengine_profile):
    import providers

    assert providers.get_provider_profile("ark") is volcengine_profile
    assert providers.get_provider_profile("volcengine-ark") is volcengine_profile


def test_auth_registry_and_credentials_resolve_volcengine(volcengine_profile, monkeypatch):
    from hermes_cli.auth import resolve_api_key_provider_credentials, resolve_provider

    assert resolve_provider("volcengine") == "volcengine"
    assert resolve_provider("ark") == "volcengine"
    monkeypatch.setenv("ARK_API_KEY", "ark-test-key-123456")
    monkeypatch.delenv("ARK_BASE_URL", raising=False)
    creds = resolve_api_key_provider_credentials("volcengine")
    assert creds["api_key"] == "ark-test-key-123456"
    assert creds["base_url"] == "https://ark.cn-beijing.volces.com/api/v3"
