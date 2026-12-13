#!/usr/bin/env python3
"""Fail when a test grows a host ``skipif`` instead of the ``platforms(...)`` lane marker.

The OS lanes are marker-driven. ``.github/workflows/tests-os.yml`` builds each job's file list
from ``scripts/ci/list_os_marked_tests.py platforms("windows")`` (and ``"posix"``), then runs
``-m platforms("...")``. A ``@pytest.mark.skipif(sys.platform == "win32", ...)`` is invisible to
that selector: the file is never imported by the lane it is skipping for, so nothing verifies that
the skip is still needed, and a skip that has become wrong (the code now works on that host) stays
forever. ``tests/AGENTS.md`` states the rule; this check keeps it from eroding.

Flags, per ``tests/**/*.py``: every ``pytest.mark.skipif(...)`` (or bare ``skipif(...)``) whose
condition mentions ``sys.platform`` or ``os.name``. ``pytest.mark.xfail`` is not counted (an
expected failure still runs, so the lane still selecting the file is harmless).

Opt out of one line with ``# host-skip: ok — <why>`` on that line or the line above. Legitimate
reasons: the skip is about a host *capability* the markers do not model (a missing binary, an
OS-version-specific bug) and the file is already selected by the lane that matters.

``tests/fixtures/host_skipif_baseline.json`` maps the files that already carried host ``skipif``
marks when this check landed to their count. It is a burn-down list, not a policy: replace the
mark with ``platforms("posix")``/``platforms("windows")`` and drop the entry. A baseline file
gaining marks fails the check; an entry that overstates a file is reported as an advisory so
parallel clean-ups never turn CI red — refresh it with ``--print-baseline``
(``--strict-baseline`` turns those advisories into failures).

Run: python scripts/ci/check_host_platform_skips.py [root] [--print-baseline] [--strict-baseline]
Exit codes: 0 = clean, 1 = violation, 2 = inventory/analysis error.
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
from pathlib import Path

BASELINE = "tests/fixtures/host_skipif_baseline.json"
OPT_OUT = "host-skip: ok"
_CONDITION_ATOMS = {"sys.platform", "platform.system", "os.name"}


class InventoryError(RuntimeError):
    """The tracked-file inventory could not be built."""


def _tracked_test_files(root: Path) -> list[str]:
    """Tracked ``tests/**/*.py`` paths (repo-relative, POSIX separators)."""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "tests"],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise InventoryError(
            f"git ls-files exited {proc.returncode}: {proc.stderr.decode(errors='replace').strip()}"
        )
    files = sorted(
        name.replace("\\", "/")
        for name in proc.stdout.decode(errors="replace").split("\0")
        if name.endswith(".py")
    )
    if not files:
        raise InventoryError(f"no tracked tests/*.py under {root} — refusing to pass an empty inventory")
    return files


def _dotted(node: ast.expr) -> str:
    """``sys.platform`` for a plain attribute chain, else ''."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _mentions_host_condition(call: ast.Call) -> bool:
    return any(_dotted(sub) in _CONDITION_ATOMS for arg in call.args for sub in ast.walk(arg))


def _is_skipif(call: ast.Call) -> bool:
    func = call.func
    return (isinstance(func, ast.Attribute) and func.attr == "skipif") or (
        isinstance(func, ast.Name) and func.id == "skipif"
    )


def _opted_out(lines: list[str], lineno: int) -> bool:
    """``host-skip: ok`` on the mark's line or the one directly above it."""
    for index in (lineno - 1, lineno - 2):
        if 0 <= index < len(lines) and OPT_OUT in lines[index]:
            return True
    return False


def scan(root: Path, relpath: str) -> list[int]:
    """1-based line numbers of host ``skipif`` marks in one file."""
    try:
        source = (root / relpath).read_bytes()
    except OSError as exc:
        raise InventoryError(f"{relpath}: cannot read: {exc}") from exc
    try:
        tree = ast.parse(source, filename=relpath)
    except SyntaxError as exc:
        hint = (
            f" (this is {sys.version.split()[0]}; the tree targets 3.15 — see .python-version)"
            if sys.version_info < (3, 15) else ""
        )
        raise InventoryError(f"{relpath}: cannot parse: {exc}{hint}") from exc
    lines = source.decode("utf-8", errors="replace").splitlines()
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_skipif(node) and _mentions_host_condition(node)
        and not _opted_out(lines, node.lineno)
    ]


def inventory(root: Path) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for relpath in _tracked_test_files(root):
        sites = scan(root, relpath)
        if sites:
            found[relpath] = sites
    return found


def load_baseline(root: Path) -> dict[str, int]:
    path = root / BASELINE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InventoryError(f"{BASELINE}: cannot read: {exc}") from exc
    files = data.get("files")
    if not isinstance(files, dict) or not all(isinstance(v, int) for v in files.values()):
        raise InventoryError(f"{BASELINE}: expected {{'files': {{path: count}}}}")
    return files


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("root", nargs="?", default=None)
    parser.add_argument("--print-baseline", action="store_true")
    parser.add_argument("--strict-baseline", action="store_true")
    args = parser.parse_args(argv[1:])
    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]

    try:
        found = inventory(root)
        if args.print_baseline:
            payload = {"files": {path: len(sites) for path, sites in sorted(found.items())}}
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        baseline = load_baseline(root)
    except InventoryError as exc:
        print(f"inventory/analysis error: {exc}", file=sys.stderr)
        return 2

    growth: list[str] = []
    stale: list[str] = []
    for path, sites in sorted(found.items()):
        allowed = baseline.get(path, 0)
        if len(sites) > allowed:
            growth.extend(f"{path}:{line}: host skipif (baseline allows {allowed} in this file)" for line in sites)
    for path, allowed in sorted(baseline.items()):
        if len(found.get(path, [])) < allowed:
            stale.append(f"{path}: baseline says {allowed}, found {len(found.get(path, []))}")

    for line in growth:
        print(line)
    for line in stale:
        print(f"advisory: burn-down not recorded: {line}", file=sys.stderr)

    total = sum(len(sites) for sites in found.values())
    if growth:
        print(
            f"\n{len(growth)} new host skipif mark(s): mark the file with platforms(\"posix\") or "
            f"platforms(\"windows\") so the OS lane selects it (tests/AGENTS.md), or justify one "
            f"line with `# {OPT_OUT} — <why>`",
            file=sys.stderr,
        )
        return 1
    if stale and args.strict_baseline:
        print(f"\n{len(stale)} stale baseline entr(ies): refresh with --print-baseline", file=sys.stderr)
        return 1
    print(f"ok: {total} host skipif(s) in {len(found)} file(s), none new")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))