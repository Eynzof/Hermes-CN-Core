"""Regression for #176: Volcengine Ark has provider metadata (endpoint, env
var, aliases) so the model picker and ``hermes auth`` recognise it.

Standard OpenAI-compatible Ark endpoint; the model picker lists volcengine/*
models from models.dev when the key is set.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def volcengine_profile():
    """Resolve the registered Volcengine profile through the real discovery path."""
    import model_tools  # triggers plugin discovery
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


def test_auth_registry_resolves_the_ark_alias(volcengine_profile):
    from hermes_cli.auth import resolve_provider

    assert resolve_provider("volcengine") == "volcengine"
    assert resolve_provider("ark") == "volcengine"