"""[CN-fork] P-055: OpenViking runtime status for the CN Desktop memory page.

Migrated from the fork's ``tests/plugins/memory/test_openviking_provider.py`` (#122). The CN core serves
``GET /api/memory/providers/openviking/status`` from ``get_runtime_status()``; ``get_status_config()`` and the
profile-endpoint availability are official (checked here so a plugin bump cannot drop them silently).
"""
from __future__ import annotations

import pytest

from tests.cn_plugin_mirror.conftest import load_mirror_plugin

_ENV = ("OPENVIKING_ENDPOINT", "OPENVIKING_API_KEY", "OPENVIKING_ACCOUNT", "OPENVIKING_USER", "OPENVIKING_AGENT",
        "OPENVIKING_EXTRA_HEADERS", "OPENVIKING_CONFIG_FILE", "OPENVIKING_CLI_CONFIG_FILE")


@pytest.fixture
def ov(monkeypatch):
    module = load_mirror_plugin("openviking")
    for key in _ENV:
        monkeypatch.delenv(key, raising=False)
    return module


def test_direct_profile_endpoint_is_available_and_used(ov, monkeypatch):
    cfg = {"endpoint": "http://127.0.0.1:1933", "account": "profile-account", "user": "profile-user", "agent": "profile-agent"}
    monkeypatch.setattr(ov, "_load_hermes_openviking_config", lambda *a, **k: dict(cfg))
    settings = ov._resolve_connection_settings(ov._load_hermes_openviking_config())
    assert ov.OpenVikingMemoryProvider().is_available() is True
    assert (settings["endpoint"], settings["account"], settings["user"], settings["agent"]) == (
        "http://127.0.0.1:1933", "profile-account", "profile-user", "profile-agent")
    assert hasattr(ov.OpenVikingMemoryProvider, "get_status_config")


def test_runtime_status_aggregates_components_without_returning_secret(ov, monkeypatch):
    monkeypatch.setattr(ov, "_load_hermes_openviking_config", lambda *a, **k: {"endpoint": "http://ov.local", "agent": "hermes"})

    class FakeClient:
        def __init__(self, endpoint, api_key, **kwargs):
            assert endpoint == "http://ov.local"
            assert api_key == ""

        def get(self, path, **kwargs):
            return {
                "/health": {"status": "ok", "healthy": True, "version": "0.3.26", "auth_mode": "dev"},
                "/ready": {"status": "ready", "checks": {"vectordb": "ok", "embedding": "ok"}},
                "/api/v1/system/status": {"result": {"initialized": True}},
                "/api/v1/observer/system": {"result": {"is_healthy": True, "components": {
                    "models": {"is_healthy": True, "status": "VLM Models\n| Model | Provider | Calls | Prompt | Completion | Total | Last Updated |\n| vision-1 | openai | 2 | 10 | 4 | 14 | now |"},
                    "queue": {"is_healthy": True, "status": "| Queue | Pending | In Progress | Processed | Requeued | Errors | Total |\n| memory | 1 | 2 | 3 | 0 | 0 | 6 |"},
                    "vikingdb": {"is_healthy": True}}}},
                "/api/v1/console/dashboard/summary": {"result": {"context_counts": {"memories": 8}}},
                "/api/v1/stats/memories": {"result": {"total_memories": 8, "by_category": {"preference": 3}}},
                "/api/v1/tasks": {"result": [{"task_id": "task-1", "status": "done", "private": "drop"}]},
            }[path]

    monkeypatch.setattr(ov, "_VikingClient", FakeClient)
    status = ov.OpenVikingMemoryProvider().get_runtime_status()
    assert status["reachable"] is True and status["healthy"] is True
    assert status["version"] == "0.3.26"
    assert status["console_url"] == "http://ov.local/studio"
    assert status["details"]["kind"] == "openviking"
    assert status["details"]["model_usage"][0] == {"kind": "vlm", "model": "vision-1", "provider": "openai", "calls": 2,
                                                   "prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14,
                                                   "last_updated": "now"}
    assert status["details"]["queue_usage"][0]["pending"] == 1
    assert status["details"]["memory_stats"]["total_memories"] == 8
    assert status["details"]["tasks"] == [{"task_id": "task-1", "status": "done"}]
    assert "api_key" not in repr(status)


def test_runtime_status_keeps_partial_openviking_data(ov, monkeypatch):
    monkeypatch.setattr(ov, "_load_hermes_openviking_config", lambda *a, **k: {"endpoint": "http://ov.local"})

    class PartialClient:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, path, **kwargs):
            if path == "/health":
                return {"status": "ok", "healthy": True, "version": "0.3.26"}
            if path == "/ready":
                return {"status": "ready", "checks": {"vectordb": "ok"}}
            raise OSError("component unavailable")

    monkeypatch.setattr(ov, "_VikingClient", PartialClient)
    status = ov.OpenVikingMemoryProvider().get_runtime_status()
    assert status["reachable"] is True and status["healthy"] is True
    assert "summary: component unavailable" in status["error"]


def test_runtime_status_when_not_configured(ov, monkeypatch):
    monkeypatch.setattr(ov, "_load_hermes_openviking_config", lambda *a, **k: {})
    monkeypatch.setattr(ov.OpenVikingMemoryProvider, "is_available", lambda self: False)
    status = ov.OpenVikingMemoryProvider().get_runtime_status()
    assert status["configured"] is False and status["reachable"] is False
    assert status["error"] == "OpenViking is not configured."
