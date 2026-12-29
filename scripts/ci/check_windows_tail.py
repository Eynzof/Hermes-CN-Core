#!/usr/bin/env python3
"""Shrink-only ratchet for the Windows long tail.

``windows_tail_status.json`` lists every test file that failed on native Windows when
the tail was frozen, with its failure count. A Windows lane run must stay a strict
subset of that set:

* a failing file that is NOT listed  -> fail (the tail regrew);
* a listed file's count grew         -> fail (an existing red got worse);
* a listed file that no longer fails -> fail (stale entry: remove it in the same
  commit, so the appendix and the JSON keep telling the truth).

The set only shrinks. ``--update`` rewrites the JSON from a run that is green for the
files being removed (use it while closing a workstream, never in CI).

    python scripts/ci/check_windows_tail.py .cache/win_mid.log
    python scripts/ci/check_windows_tail.py --update .cache/win_mid.log
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_tail_report import parse_log

STATUS = Path(__file__).resolve().parent / "windows_tail_status.json"


def load_status(path: Path = STATUS) -> dict[str, int]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    known = data.get("known_failing", {})
    if not isinstance(known, dict):
        raise SystemExit(f"{path}: expected {{\"known_failing\": {{path: count}}}}")
    return {str(k).replace("\\", "/"): int(v) for k, v in known.items()}


def run_failures(log: Path) -> dict[str, int]:
    return {path: int(row["failed"]) for path, row in parse_log(
        log.read_text(encoding="utf-8-sig", errors="replace")).items()}


def diff(known: dict[str, int], seen: dict[str, int]) -> list[str]:
    """Every ratchet violation, one human-readable line each."""
    problems = [
        f"new failing file (add a fix or a documented mark, never an entry): {path} ({seen[path]})"
        for path in sorted(set(seen) - set(known))
    ]
    problems += [
        f"failure count grew: {path} ({known[path]} -> {seen[path]})"
        for path in sorted(set(seen) & set(known)) if seen[path] > known[path]
    ]
    problems += [
        f"stale entry (green now): {path} ({known[path]}) — remove it from "
        f"{STATUS.name} and fill the appendix's resolution"
        for path in sorted(set(known) - set(seen))
    ]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("log", type=Path, help="a full-suite runner log from the Windows lane")
    parser.add_argument("--update", action="store_true",
                        help="rewrite the status file from this run (closing a workstream)")
    parser.add_argument("--status", type=Path, default=STATUS)
    args = parser.parse_args(argv)
    seen = run_failures(args.log)
    if args.update:
        args.status.write_text(json.dumps({"known_failing": dict(sorted(seen.items()))}, indent=2) + "\n",
                               encoding="utf-8", newline="")
        print(f"{args.status}: {len(seen)} known-failing file(s), {sum(seen.values())} failure(s)")
        return 0
    problems = diff(load_status(args.status), seen)
    if not problems:
        print(f"windows tail ratchet: {len(seen)} failing file(s), all already known")
        return 0
    print("windows tail ratchet FAILED:", file=sys.stderr)
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())