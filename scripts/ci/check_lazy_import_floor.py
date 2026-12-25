#!/usr/bin/env python3
"""Fail when a file the historical updater parses on Python 3.11 contains a lazy import.

``lazy import`` is Python 3.15 syntax (PEP 810) and a ``SyntaxError`` on 3.11-3.14.
``pyproject.toml`` keeps ``requires-python = ">=3.11,<3.16"`` for one reason: an install
still on an older minor must be able to run ``hermes update`` and get moved forward
(``tests/compat/README.md``). The old updater pulls the new tree, swaps the checkout and then
*imports helpers from the new tree* while still running on the old interpreter
(``hermes_cli/update_cmd.py::_m`` and ``hermes_cli/_update_takeover.py``). One lazy import in
that closure bricks the update for every 3.11-3.14 user, so this guard computes the closure
instead of trusting a hand-kept list.

How the parse-floor set is built:

1. **Seed.** Every ``.py`` path in ``tests/compat/old_updater_surface.json``
   (``stats.*.files_analyzed`` plus ``stats.*.entrypoint_paths``).
2. **Module-level closure.** For every seeded file, the modules imported at module scope
   (``import``/``from ... import`` in the module body, including inside module-level
   ``if``/``try``/``with``/``for`` blocks, excluding function and class bodies) are resolved to
   repository files and added to the set. Relative imports resolve against the file's package;
   ``from a.b import c`` prefers the submodule ``a.b.c`` and falls back to the package
   ``a.b``. Importing ``a.b.c`` also executes ``a/__init__.py`` and ``a/b/__init__.py``, so
   every parent package ``__init__`` is in the set too. Repeat until a fixed point.

The check never passes by scanning nothing: an inventory that cannot be built (not a repo,
git failure) or that yields no files FAILS (exit 2), the same fail-closed policy as
``scripts/ci/check_lazy_deps_imports.py``. A tracked file that cannot be read or parsed also
fails the run instead of being skipped.

Boundary: this covers what an update *parses*, i.e. module-level imports. A module the update
path imports **inside a function** is not in the set (``run_agent``, for one, is only reached
from ``hermes_cli.main``'s warm-up, never while ``hermes update`` runs), so keep update-time
work in ``update_cmd``/``_update_takeover`` and their module-level imports: those are enforced.

Exit codes: 0 = clean, 1 = offenders found (exact ``path:line`` sites on stdout),
2 = inventory/analysis error.

Usage:
    python scripts/ci/check_lazy_import_floor.py [repo_root] [--print-closure]

Wired into ``python scripts/check`` (recipe ``lazy-floor``) and
``.github/workflows/repo-guards.yml`` as a blocking step; the contract tests driving this CLI
against fixture repos live in ``tests/ci/test_lazy_import_floor.py``.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

SURFACE = "tests/compat/old_updater_surface.json"


class InventoryError(RuntimeError):
    """The tracked-file inventory or its parse could not be built."""


def _tracked_python_files(root: Path) -> list[str]:
    """Tracked ``*.py`` paths (repo-relative, POSIX separators)."""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.py"],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise InventoryError(
            f"git ls-files exited {proc.returncode}: "
            f"{proc.stderr.decode(errors='replace').strip()}"
        )
    deleted = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--deleted", "-z", "--", "*.py"],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if deleted.returncode != 0:
        raise InventoryError(
            f"git ls-files --deleted exited {deleted.returncode}: "
            f"{deleted.stderr.decode(errors='replace').strip()}"
        )
    removed = set(deleted.stdout.decode(errors="replace").split("\0")) if deleted.stdout else set()
    files = sorted(
        name.replace("\\", "/")
        for name in proc.stdout.decode(errors="replace").split("\0")
        if name.endswith(".py") and name not in removed
    )
    if not files:
        raise InventoryError(f"no tracked *.py files under {root} — refusing to pass an empty inventory")
    return files


def module_name(relpath: str) -> str:
    """``a/b/c.py`` -> ``a.b.c``; ``a/b/__init__.py`` -> ``a.b``; ``c.py`` -> ``c``."""
    parts = list(PurePosixPath(relpath).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_of(relpath: str) -> str:
    """Dotted package a relative import inside *relpath* resolves against ('' for the root)."""
    parts = list(PurePosixPath(relpath).with_suffix("").parts)
    return ".".join(parts[:-1])


def _relative_base(relpath: str, level: int) -> str | None:
    """Absolute module prefix for ``level`` dots, or None when it escapes the repo root."""
    parts = _package_of(relpath).split(".") if _package_of(relpath) else []
    up = level - 1
    if up > len(parts):
        return None
    return ".".join(parts[: len(parts) - up] if up else parts)


def _module_level_statements(body: list[ast.stmt]):
    """Yield module-level statements, descending into blocks that still execute at import."""
    for node in body:
        yield node
        if isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While, ast.AsyncWith, ast.AsyncFor)):
            for field in ("body", "orelse", "finalbody"):
                inner = getattr(node, field, None)
                if inner:
                    yield from _module_level_statements(inner)
            for handler in getattr(node, "handlers", ()):
                yield from _module_level_statements(handler.body)
        elif isinstance(node, ast.ExceptHandler):  # pragma: no cover - handled above
            yield from _module_level_statements(node.body)


def module_level_imports(relpath: str, tree: ast.Module) -> set[str]:
    """Absolute module names imported at module scope by *tree*."""
    found: set[str] = set()
    for node in _module_level_statements(tree.body):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _relative_base(relpath, node.level)
                if base is None:
                    continue
                prefix = f"{base}.{node.module}" if node.module else base
            else:
                prefix = node.module or ""
            if not prefix:
                continue
            found.add(prefix)
            for alias in node.names:
                if alias.name == "*":
                    continue
                found.add(f"{prefix}.{alias.name}")
    return found


def lazy_import_lines(tree: ast.Module) -> list[int]:
    """Line numbers of ``lazy import`` statements anywhere in *tree*."""
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom)) and getattr(node, "is_lazy", 0)
    )


def _parse(root: Path, relpath: str) -> ast.Module:
    try:
        source = (root / relpath).read_bytes()
    except OSError as exc:
        raise InventoryError(f"{relpath}: cannot read: {exc}") from exc
    try:
        return ast.parse(source, filename=relpath)
    except (SyntaxError, ValueError) as exc:
        raise InventoryError(f"{relpath}: cannot parse: {exc}") from exc


def seed_paths(surface: Path) -> list[str]:
    """Repo-relative files the frozen old-updater surface says an updater loads."""
    try:
        data = json.loads(surface.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InventoryError(f"{surface}: surface cannot be read: {exc}") from exc
    stats = data.get("stats")
    if not isinstance(stats, dict) or not stats:
        raise InventoryError(f"{surface}: no 'stats' block — refusing to guess the seed")
    paths: set[str] = set()
    for block in stats.values():
        if not isinstance(block, dict):
            continue
        for key in ("files_analyzed", "entrypoint_paths"):
            for path in block.get(key) or ():
                if isinstance(path, str) and path.endswith(".py"):
                    paths.add(path.replace("\\", "/"))
    if not paths:
        raise InventoryError(f"{surface}: the seed is empty — refusing to pass an empty parse floor")
    return sorted(paths)


def parse_floor(root: Path, seed: list[str]) -> dict[str, str]:
    """``relpath -> importer chain`` for every file the old updater may parse at module level."""
    index = {module_name(rel): rel for rel in _tracked_python_files(root)}
    tracked = set(index.values())
    trees: dict[str, ast.Module] = {}

    def load(rel: str) -> ast.Module:
        if rel not in trees:
            trees[rel] = _parse(root, rel)
        return trees[rel]

    def package_inits(name: str) -> list[str]:
        """``pkg.sub.mod`` -> ``pkg/__init__.py``, ``pkg/sub/__init__.py`` (import executes both)."""
        parts = name.split(".")
        return [index[".".join(parts[: i + 1])] for i in range(len(parts) - 1) if ".".join(parts[: i + 1]) in index]

    chain: dict[str, str] = {}
    todo: list[tuple[str, str]] = []
    for rel in seed:
        if rel in tracked and rel not in chain:
            chain[rel] = "seed"
            todo.append((rel, "seed"))
    while todo:
        rel, via = todo.pop()
        for name in sorted(module_level_imports(rel, load(rel))):
            target = index.get(name)
            if target is None:
                continue
            reachable = [*package_inits(name), target]
            for candidate in reachable:
                if candidate in chain:
                    continue
                chain[candidate] = f"{via} -> {name}"
                todo.append((candidate, f"{via} -> {name}"))
    return chain


def find_offenders(root: Path, protected: dict[str, str]) -> list[str]:
    offenders: list[str] = []
    for rel, via in sorted(protected.items()):
        if not (root / rel).exists():
            continue
        for line in lazy_import_lines(_parse(root, rel)):
            offenders.append(f"{rel}:{line}: lazy import inside the 3.11 updater parse floor (via {via})")
    return offenders


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("--")]
    root = Path(args[0]).resolve() if args else Path(__file__).resolve().parents[2]
    if not root.is_dir():
        print(f"no such directory: {root}", file=sys.stderr)
        return 2
    try:
        protected = parse_floor(root, seed_paths(root / SURFACE))
    except InventoryError as exc:
        print(f"inventory/analysis error: {exc}", file=sys.stderr)
        return 2
    if "--print-closure" in argv:
        for rel, via in sorted(protected.items()):
            print(f"{rel}\t{via}")
        return 0
    offenders = find_offenders(root, protected)
    if offenders:
        print("\n".join(offenders))
        print(
            f"{len(offenders)} lazy import(s) inside the {len(protected)}-file 3.11 updater parse floor: "
            "make the import call-time instead (this guard has no allowlist)",
            file=sys.stderr,
        )
        return 1
    print(f"ok: {len(protected)} files in the parse floor, none lazy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))