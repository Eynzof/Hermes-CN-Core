"""[CN-fork] P-055 + 022867712e: Hindsight runtime status and frozen-runtime gates.

Runtime-status cases migrated from the fork's ``tests/plugins/memory/test_hindsight_provider.py`` (#122);
the CN core serves ``GET /api/memory/providers/hindsight/status`` from ``get_runtime_status()``.
"""
from __future__ import annotations

import sys
import types
import urllib.error

import pytest

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


@pytest.fixture
def hs(monkeypatch):
    module = load_mirror_plugin("hindsight")
    for key in ("HINDSIGHT_API_KEY", "HINDSIGHT_API_URL", "HINDSIGHT_BANK_ID", "HINDSIGHT_MODE"):
        monkeypatch.delenv(key, raising=False)
    # The provider is configured; whether hindsight-client is importable is not what these tests cover.
    monkeypatch.setattr(module.HindsightMemoryProvider, "is_available", lambda self: True)
    return module


def _config(monkeypatch, hs, cfg):
    monkeypatch.setattr(hs, "_load_config", lambda: dict(cfg))


def test_runtime_status_aggregates_bank_stats_and_runtime_config(hs, monkeypatch):
    requests = []
    _config(monkeypatch, hs, {"mode": "local_external", "api_url": "http://hindsight.local:8888", "apiKey": "secret-key",
                              "bank_id": "bank-a", "dashboard_url": "http://hindsight.local:9999/dashboard"})

    def fake_get(api_url, path, api_key, timeout=3.0):
        requests.append((api_url, path, api_key))
        if path == "/health":
            return {"status": "healthy", "database": "healthy"}
        if path == "/version":
            return {"api_version": "0.6.1", "features": {"observations": True}}
        if path == "/v1/default/banks":
            return {"banks": [{"bank_id": "bank-a", "name": "Hermes", "fact_count": 12}]}
        if path.endswith("/stats"):
            return {"total_nodes": 12, "total_documents": 3, "pending_operations": 1, "failed_operations": 0}
        if path.endswith("/runtime-config"):
            return {"model_stack": {"embedding": {"provider": "local", "model": "embed-1"}}, "api_key": "must-not-leak",
                    "llm": {"Authorization": "Bearer x", "model": "m"}}
        raise AssertionError(path)

    monkeypatch.setattr(hs, "_hindsight_get_json", fake_get)
    status = hs.HindsightMemoryProvider().get_runtime_status()
    assert status["reachable"] is True and status["healthy"] is True
    assert status["version"] == "0.6.1"
    assert status["console_url"] == "http://hindsight.local:9999/dashboard"
    assert status["details"]["bank_id"] == "bank-a"
    assert status["details"]["bank"]["name"] == "Hermes"
    assert status["details"]["stats"]["total_documents"] == 3
    assert status["details"]["runtime_config"] == {"model_stack": {"embedding": {"provider": "local", "model": "embed-1"}},
                                                   "llm": {"model": "m"}}
    assert "must-not-leak" not in repr(status) and "secret-key" not in repr(status)
    assert requests and all(request[2] == "secret-key" for request in requests)


def test_runtime_status_treats_missing_runtime_config_as_healthy(hs, monkeypatch):
    _config(monkeypatch, hs, {"mode": "local_external", "api_url": "http://hindsight.local:8888", "bank_id": "bank-a"})

    def fake_get(api_url, path, api_key, timeout=3.0):
        if path == "/health":
            return {"status": "healthy", "database": "healthy"}
        if path == "/version":
            return {"api_version": "0.5.0"}
        if path == "/v1/default/banks":
            return {"banks": [{"bank_id": "bank-a"}]}
        if path.endswith("/stats"):
            return {"failed_operations": 0}
        if path.endswith("/runtime-config"):
            raise urllib.error.HTTPError("http://hindsight.local", 404, "Not Found", {}, None)
        raise AssertionError(path)

    monkeypatch.setattr(hs, "_hindsight_get_json", fake_get)
    status = hs.HindsightMemoryProvider().get_runtime_status()
    assert status["healthy"] is True
    assert status["details"]["runtime_config"] is None
    assert status["error"] == ""


def test_runtime_status_does_not_substitute_an_unrelated_bank(hs, monkeypatch):
    _config(monkeypatch, hs, {"mode": "local_external", "api_url": "http://hindsight.local:8888", "bank_id": "hermes"})
    requested = []

    def fake_get(api_url, path, api_key, timeout=3.0):
        requested.append(path)
        if path == "/health":
            return {"status": "healthy", "database": "healthy"}
        if path == "/version":
            return {"api_version": "0.8.2"}
        if path == "/v1/default/banks":
            return {"banks": [{"bank_id": "another-bank", "name": "Other"}]}
        if path.endswith("/stats"):
            return {"bank_id": "hermes", "failed_operations": 0}
        if path.endswith("/runtime-config"):
            raise urllib.error.HTTPError("http://hindsight.local", 404, "Not Found", {}, None)
        raise AssertionError(path)

    monkeypatch.setattr(hs, "_hindsight_get_json", fake_get)
    status = hs.HindsightMemoryProvider().get_runtime_status()
    assert status["healthy"] is True
    assert status["details"]["bank_id"] == "hermes" and status["details"]["bank"] is None
    assert "/v1/default/banks/hermes/stats" in requested
    assert all("another-bank" not in path for path in requested)


def test_runtime_status_uses_the_banks_config_bank(hs, monkeypatch):
    _config(monkeypatch, hs, {"mode": "cloud", "apiKey": "k", "banks": {"hermes": {"bankId": "from-banks"}}})
    seen = []

    def fake_get(api_url, path, api_key, timeout=3.0):
        seen.append((api_url, path))
        return {}

    monkeypatch.setattr(hs, "_hindsight_get_json", fake_get)
    status = hs.HindsightMemoryProvider().get_runtime_status()
    assert status["details"]["bank_id"] == "from-banks"
    assert status["endpoint"] == hs._DEFAULT_API_URL
    assert status["console_url"] == "https://ui.hindsight.vectorize.io"
    assert (hs._DEFAULT_API_URL, "/v1/default/banks/from-banks/stats") in seen


def test_runtime_status_reports_hindsight_offline(hs, monkeypatch):
    _config(monkeypatch, hs, {"mode": "local_external", "api_url": "http://hindsight.local:8888"})

    def offline(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(hs, "_hindsight_get_json", offline)
    status = hs.HindsightMemoryProvider().get_runtime_status()
    assert status["configured"] is True
    assert status["reachable"] is False and status["healthy"] is False
    assert "connection refused" in status["error"]


def test_dashboard_url_is_in_the_config_schema():
    hs = load_mirror_plugin("hindsight")
    keys = {(f["key"], (f.get("when") or {}).get("mode")) for f in hs.HindsightMemoryProvider().get_config_schema()}
    assert ("dashboard_url", "local_external") in keys


# -- frozen CN runtime (022867712e) -------------------------------------------------------------

def _frozen_hindsight(monkeypatch, *, activated: bool):
    module = types.ModuleType("tools.frozen_hindsight")
    module.INSTALL_HINT = "请运行 hermes memory install hindsight 安装外部记忆组件，然后重启 Hermes。"
    module.activate = lambda: activated
    monkeypatch.setitem(sys.modules, "tools.frozen_hindsight", module)
    return module


def test_frozen_runtime_refuses_local_modes(monkeypatch, frozen_runtime):
    hs = load_mirror_plugin("hindsight")
    _frozen_hindsight(monkeypatch, activated=True)
    monkeypatch.setattr(hs, "_load_config", lambda: {"mode": "local_embedded"})
    provider = hs.HindsightMemoryProvider()
    assert provider.is_available() is False
    assert provider.unavailable_reason() == hs._CN_FROZEN_LOCAL_MODE_MSG
    provider._mode = "local_embedded"
    with pytest.raises(RuntimeError, match="自托管模式"):
        provider._get_client()


def test_frozen_runtime_without_extension_wheels_asks_to_install(monkeypatch, frozen_runtime):
    hs = load_mirror_plugin("hindsight")
    stub = _frozen_hindsight(monkeypatch, activated=False)
    monkeypatch.setattr(hs, "_load_config", lambda: {"mode": "local_external", "api_url": "http://h:8888"})
    provider = hs.HindsightMemoryProvider()
    assert provider.is_available() is False
    assert provider.unavailable_reason() == stub.INSTALL_HINT


def test_frozen_runtime_with_extension_wheels_uses_normal_checks(monkeypatch, frozen_runtime):
    hs = load_mirror_plugin("hindsight")
    _frozen_hindsight(monkeypatch, activated=True)
    monkeypatch.setattr(hs, "_load_config", lambda: {"mode": "local_external", "api_url": "http://h:8888"})
    monkeypatch.setattr(hs, "_check_local_runtime", lambda modules=None: types.SimpleNamespace(available=True, reason=None))
    assert hs.HindsightMemoryProvider().is_available() is True


def test_not_frozen_ignores_the_extension_loader(monkeypatch):
    hs = load_mirror_plugin("hindsight")
    monkeypatch.delattr(sys, "frozen", raising=False)
    _frozen_hindsight(monkeypatch, activated=False)
    monkeypatch.setattr(hs, "_load_config", lambda: {"mode": "local_external", "api_url": "http://h:8888"})
    monkeypatch.setattr(hs, "_check_local_runtime", lambda modules=None: types.SimpleNamespace(available=True, reason=None))
    assert hs.HindsightMemoryProvider().is_available() is True
