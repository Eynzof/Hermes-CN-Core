#!/usr/bin/env python3
"""[CN-fork] P-117: place the mirrored plugins in the bundled ``plugins/`` tree before freezing.

The frozen CN runtime cannot run PM's plugin install (it needs an interpreter and an environment of its
own), so the plugins in ``cn_plugin_mirror/MIRROR.yaml`` ship already in place: gateway platforms under
``plugins/platforms/<name>/``, memory providers under ``plugins/memory/<name>/``, model providers (Google, v1.0) under
``plugins/model-providers/<name>/``. The kernel loads them like
any bundled plugin and PM is never asked. Runs only in the release build; the copies are never committed.

Usage: python scripts/cn_bundle_plugins.py [--plugins-dir DIR]

Two things differ from the mirrored tree:
* ``pyproject.toml`` / ``uv.lock`` stay out, as in ``hermes_cli.cn_plugin_mirror.materialize``: the
  dependencies are frozen into the runtime (``cn-desktop`` extra).
* A platform plugin's ``core_ships_<name>()`` guard is switched off. It keeps the plugin inactive while
  ``plugins/platforms/<name>`` exists, and here that directory is the plugin itself.
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # entry point: repo root for hermes_yaml
import hermes_yaml as yaml

from scripts.cn_vendor_plugins import ROOT, _entries, _tree

CATEGORY_DIR = {"platform": "platforms", "memory": "memory", "models": "model-providers"}
_SKIP = shutil.ignore_patterns("pyproject.toml", "uv.lock", "__pycache__", "*.pyc", ".git")


def _disable_core_guard(plugin: Path, name: str) -> None:
    guard = re.compile(rf"^    if core_ships_{re.escape(name)}\(\):$", re.MULTILINE)
    hits = []
    for module in sorted(plugin.glob("*.py")):
        source = module.read_text(encoding="utf-8-sig")
        if found := len(guard.findall(source)):
            hits += [module] * found
            module.write_text(guard.sub("    if False:  # [CN-fork] P-117: this is the bundled copy", source),
                              encoding="utf-8", newline="\n")
    if len(hits) != 1:
        raise SystemExit(f"{name}: expected exactly one core_ships_{name}() guard, found {len(hits)}")


def bundle(plugins_dir: Path) -> list[Path]:
    """Copy every mirrored plugin into *plugins_dir*; refuses to replace anything already there."""
    planned = []
    for entry in _entries():
        catalog = yaml.safe_load((ROOT / "plugin-catalog" / f"{entry['name']}.yaml").read_text(encoding="utf-8-sig"))
        category = CATEGORY_DIR.get(catalog.get("category"))
        if category is None:
            raise SystemExit(f"{entry['name']}: no bundled location for category {catalog.get('category')!r}")
        source = _tree(entry) / entry["subdir"]
        if not (source / "__init__.py").is_file() or not (source / "plugin.yaml").is_file():
            raise SystemExit(f"{entry['name']}: incomplete mirror tree {source} (run scripts/cn_vendor_plugins.py)")
        target = plugins_dir / category / entry["name"]
        if target.exists():
            raise SystemExit(f"{entry['name']}: {target} already exists")
        planned.append((entry["name"], category, source, target))
    for name, category, source, target in planned:
        shutil.copytree(source, target, ignore=_SKIP)
        if category == "platforms":
            _disable_core_guard(target, name)
    return [target for *_, target in planned]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugins-dir", type=Path, default=ROOT / "plugins")
    for target in bundle(parser.parse_args().plugins_dir):
        print(f"bundled {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
