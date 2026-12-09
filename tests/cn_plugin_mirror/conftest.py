"""[CN-fork] P-110: load catalog plugins from ``cn_plugin_mirror/`` for the CN-patch tests.

The CN runtime ships the left-core plugins (D-0036) from ``cn_plugin_mirror/<owner>/<repo>/<sha>/<subdir>``
at the sha ``plugin-catalog/<name>.yaml`` pins. These tests import each plugin package from that tree
(under a private ``cn_mirror_<name>`` module name, so relative imports inside the plugin work) and cover
the fork patches carried in ``cn_plugin_mirror/patches/<name>/``.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest
import hermes_yaml as yaml

ROOT = Path(__file__).resolve().parents[2]


def mirror_plugin_dir(name: str) -> Path:
    entry = yaml.safe_load((ROOT / "plugin-catalog" / f"{name}.yaml").read_text(encoding="utf-8"))
    owner, repo = entry["repo"].rstrip("/").removesuffix(".git").split("/")[-2:]
    tree = ROOT / "cn_plugin_mirror" / owner / repo / entry["sha"]
    subdir = (entry.get("subdir") or "").strip("/")
    return tree / subdir if subdir else tree


def load_mirror_plugin(name: str, submodule: str | None = None):
    """Import the mirrored plugin package ``name`` (and optionally one of its submodules)."""
    package = f"cn_mirror_{name.replace('-', '_')}"
    if package not in sys.modules:
        plugin_dir = mirror_plugin_dir(name)
        init = plugin_dir / "__init__.py"
        if not init.is_file():
            pytest.skip(f"no mirror tree for {name} (run scripts/cn_vendor_plugins.py)")
        spec = importlib.util.spec_from_file_location(package, init, submodule_search_locations=[str(plugin_dir)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(package, None)
            raise
    return importlib.import_module(f"{package}.{submodule}") if submodule else sys.modules[package]


@pytest.fixture(autouse=True)
def _plugin_compat_names(monkeypatch):
    """Plugins outside the Hermes repo may still import pre-move core module names (e.g.
    ``agent.message_content``), which production aliases through the non-strict compat finder; the
    test suite installs a strict one, so relax it for these tests as production does."""
    for finder in sys.meta_path:
        if type(finder).__module__ == "hermes_agent.compat.finder" and getattr(finder, "strict", False):
            monkeypatch.setattr(finder, "strict", False)


@pytest.fixture
def frozen_runtime(monkeypatch):
    """Pretend to be the PyInstaller-frozen CN Desktop runtime."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return True
