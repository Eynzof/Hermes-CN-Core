"""[CN-fork] P-040 / P-015: Mem0 in the PyInstaller-frozen CN Desktop runtime.

Frozen builds cannot install packages, so ``is_available()`` reports the SDK's real importability there
(fork dev-fix #132), a missing SDK gets a packaging hint, and the setup wizard skips provider installs.
"""
from __future__ import annotations

import json

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


def _mem0(monkeypatch, cfg):
    mem0 = load_mirror_plugin("mem0")
    monkeypatch.setattr(mem0, "_load_config", lambda: dict(cfg))
    return mem0


def test_is_available_checks_sdk_only_in_frozen_runtime(monkeypatch, frozen_runtime):
    mem0 = _mem0(monkeypatch, {"mode": "platform", "api_key": "test-only"})
    monkeypatch.setattr(mem0.importlib.util, "find_spec", lambda name: None)
    assert mem0.Mem0MemoryProvider().is_available() is False
    monkeypatch.setattr(mem0.importlib.util, "find_spec", lambda name: object() if name == "mem0" else None)
    assert mem0.Mem0MemoryProvider().is_available() is True


def test_is_available_stays_config_only_outside_frozen_runtime(monkeypatch):
    mem0 = _mem0(monkeypatch, {"mode": "platform", "api_key": "test-only"})
    monkeypatch.delattr(mem0.sys, "frozen", raising=False)
    monkeypatch.setattr(mem0.importlib.util, "find_spec", lambda name: None)
    assert mem0.Mem0MemoryProvider().is_available() is True


def test_unconfigured_is_unavailable_even_when_frozen(monkeypatch, frozen_runtime):
    mem0 = _mem0(monkeypatch, {"mode": "oss", "oss": {}})
    assert mem0.Mem0MemoryProvider().is_available() is False


def test_missing_sdk_error_explains_frozen_packaging(monkeypatch):
    mem0 = _mem0(monkeypatch, {"mode": "platform", "api_key": "test-only"})
    provider = mem0.Mem0MemoryProvider()
    provider._backend = None
    provider._mode = "platform"
    provider._init_error = "No module named 'mem0'"
    error = json.loads(provider.handle_tool_call("mem0_search", {"query": "x"}))["error"]
    assert "must be bundled in the desktop installer" in error


def test_setup_skips_provider_installs_when_frozen(monkeypatch, frozen_runtime, capsys):
    setup = load_mirror_plugin("mem0", "_setup")
    monkeypatch.setattr(setup, "SECTION_REGISTRIES", [("llm", {"x": {"pip_dep": "dep-a"}}),
                                                     ("embedder", {}), ("vector", {})])
    setup._install_provider_deps("x", "none", "none")
    assert "dep-a is pre-baked in the portable runtime" in capsys.readouterr().out
