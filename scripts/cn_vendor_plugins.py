#!/usr/bin/env python3
"""[CN-fork] P-110: refresh ``cn_plugin_mirror/`` from the pins in ``plugin-catalog/``.

Hermes core moved the Chinese IM platforms and the memory providers out of core into catalog plugins
that are installed from GitHub at runtime (``hermes_cli.left_core_migration``). The CN Desktop runtime is
frozen and its users often cannot reach GitHub, so the CN runtime ships the reviewed plugin trees and
``hermes_cli.cn_plugin_mirror`` serves catalog installs from them (D-0036).

Usage: python scripts/cn_vendor_plugins.py [--cache DIR] [--check]
Each mirrored entry is exported at the exact ``sha:`` its catalog YAML pins, keeping the repository-relative
layout (``<owner>/<repo>/<sha>/<subdir>/...``) that a sparse clone would produce; ``tests/`` and packaging
files are left out. ``--check`` only verifies that every listed plugin has a mirror tree at its current pin.
CN patches on top of a mirrored tree are applied from ``cn_plugin_mirror/patches/<name>/*.patch`` after export.
"""
from __future__ import annotations

import argparse, io, shutil, subprocess, sys, tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # entry point: repo root for hermes_yaml
import hermes_yaml as yaml

ROOT = Path(__file__).resolve().parents[1]
MIRROR = ROOT / "cn_plugin_mirror"
SKIP_TOP = {"tests", "pytest.ini", ".gitignore", "conftest.py"}


def _entries() -> list[dict]:
    listed = yaml.safe_load((MIRROR / "MIRROR.yaml").read_text(encoding="utf-8-sig"))["plugins"]
    out = []
    for name in listed:
        entry = yaml.safe_load((ROOT / "plugin-catalog" / f"{name}.yaml").read_text(encoding="utf-8-sig"))
        owner, repo = entry["repo"].rstrip("/").removesuffix(".git").split("/")[-2:]
        out.append({"name": name, "owner": owner, "repo": repo, "url": entry["repo"], "sha": entry["sha"],
                    "subdir": (entry.get("subdir") or "").strip("/")})
    return out


def _tree(e: dict) -> Path:
    return MIRROR / e["owner"] / e["repo"] / e["sha"]


def _export(e: dict, cache: Path) -> None:
    clone = cache / f"{e['owner']}__{e['repo']}"
    if not clone.is_dir():
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", e["url"], str(clone)], check=True)
    if subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{e['sha']}^{{commit}}"], check=False).returncode:
        subprocess.run(["git", "-C", str(clone), "fetch", "-q", "origin", e["sha"]], check=True)
    args = ["git", "-C", str(clone), "archive", "--format=tar", e["sha"]] + ([e["subdir"]] if e["subdir"] else [])
    data = subprocess.run(args, check=True, capture_output=True).stdout
    dest = _tree(e)
    # Two catalog entries may pin the same commit of one monorepo (retaindb and byterover): replace only
    # this entry's subdirectory, never its siblings.
    shutil.rmtree(dest / e["subdir"] if e["subdir"] else dest, ignore_errors=True)
    depth = len(Path(e["subdir"]).parts) if e["subdir"] else 0
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            rel = Path(member.name)
            inner = rel.parts[depth:]
            if not inner or inner[0] in SKIP_TOP or member.issym() or member.islnk():
                continue
            if not (member.isfile() or member.isdir()):
                continue
            tar.extract(member, dest, filter="data")
    for patch in sorted((MIRROR / "patches" / e["name"]).glob("*.patch")):
        subprocess.run(["git", "apply", "--directory", str(dest.relative_to(ROOT)), str(patch)], cwd=ROOT, check=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "hermes-cn-plugin-mirror")
    ap.add_argument("--check", action="store_true")
    ns = ap.parse_args()
    missing = []
    for e in _entries():
        if ns.check:
            if not _tree(e).is_dir():
                missing.append(f"{e['name']} @ {e['sha']}")
            continue
        ns.cache.mkdir(parents=True, exist_ok=True)
        _export(e, ns.cache)
        print(f"mirrored {e['name']} -> {_tree(e).relative_to(ROOT)}")
    if missing:
        print("missing mirror trees (run scripts/cn_vendor_plugins.py):\n  " + "\n  ".join(missing), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
