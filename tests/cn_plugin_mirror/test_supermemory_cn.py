"""[CN-fork] P-040: Supermemory in the PyInstaller-frozen CN Desktop runtime (fork dev-fix #132)."""
from __future__ import annotations

import json

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


def _sm(monkeypatch, key="test-only"):
    sm = load_mirror_plugin("supermemory")
    monkeypatch.setattr(sm, "get_secret", lambda name, default=None: key if name == "SUPERMEMORY_API_KEY" else default)
    return sm


def test_is_available_checks_sdk_only_in_frozen_runtime(monkeypatch, frozen_runtime):
    sm = _sm(monkeypatch)
    monkeypatch.setattr(sm.importlib.util, "find_spec", lambda name: None)
    assert sm.SupermemoryMemoryProvider().is_available() is False
    monkeypatch.setattr(sm.importlib.util, "find_spec", lambda name: object() if name == "supermemory" else None)
    assert sm.SupermemoryMemoryProvider().is_available() is True


def test_is_available_is_key_only_outside_frozen_runtime(monkeypatch):
    sm = _sm(monkeypatch)
    monkeypatch.delattr(sm.sys, "frozen", raising=False)
    monkeypatch.setattr(sm.importlib.util, "find_spec", lambda name: None)
    assert sm.SupermemoryMemoryProvider().is_available() is True
    assert _sm(monkeypatch, key="").SupermemoryMemoryProvider().is_available() is False


def test_missing_sdk_is_reported_instead_of_not_configured(monkeypatch, tmp_path):
    sm = _sm(monkeypatch)
    provider = sm.SupermemoryMemoryProvider()

    def no_sdk(*args, **kwargs):
        raise ImportError("the supermemory SDK 5.x is required (found none)")

    monkeypatch.setattr(sm, "_build_client", no_sdk)
    provider.initialize("session-1", hermes_home=str(tmp_path))
    assert provider._client is None
    error = json.loads(provider.handle_tool_call("supermemory_search", {"query": "x"}))["error"]
    assert "SDK not available in this runtime" in error and "ImportError" in error


def test_plain_not_configured_message_is_kept(monkeypatch):
    sm = _sm(monkeypatch, key="")
    provider = sm.SupermemoryMemoryProvider()
    assert json.loads(provider.handle_tool_call("supermemory_search", {"query": "x"}))["error"] == "Supermemory is not configured"
