#!/usr/bin/env python3
"""Summarise the Windows long-tail failures from one or more ``run_tests.sh`` logs.

The canonical runner prints every failure twice (an inline block under the file's
progress line, then the whole output again under ``=== Failure output ===``), so
counting ``FAILED`` lines directly doubles every number. This script parses the
runner's *summaries* instead — ``=== N file(s) <cause> ===`` blocks, which name each
file once — and prints one Markdown table row per failing file:

    | file | failed | cause | first error |

``failed`` is the per-file count the runner reported (``N tests failed``), ``cause``
is the summary bucket it landed in, and ``first error`` is the first pytest ``E``
line from that file's section, so triage starts from the real error and not from a
re-typed assertion.

Used by every workstream to update the appendix (``05-appendix-inventory.md``)
instead of hand-copying counts. Stdlib only, no imports from the repo.

    python scripts/ci/windows_tail_report.py .cache/win_final.log
    python scripts/ci/windows_tail_report.py --json .cache/win_final.log
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# "=== 16 files with test failures ===" / "=== 1 file that FAILED AT IMPORT/COLLECTION (0 tests ran) ==="
_BUCKET_RE = re.compile(r"^\s*=== \d+ (?:files?|file\(s\)) (?P<header>.+?) ===$")
# "  tests/hermes_cli/test_x.py  (14 tests failed)" / "...  NameError: name 'Path' is not defined"
_ROW_RE = re.compile(r"^\s+(?P<path>tests[/\\][^ ]+?\.py)(?:\s{2,}(?P<detail>.*))?$")
# "--- tests/hermes_cli/test_x.py ---" starts the file's own failure output.
_SECTION_RE = re.compile(r"^\s*--- (?P<path>tests[/\\].+?\.py) ---$")
_COUNT_RE = re.compile(r"(?P<n>\d+) tests? failed")
_BOX = "║"


def _bucket_name(header: str) -> str:
    """A short cause label for a summary header."""
    if "IMPORT/COLLECTION" in header:
        return "collect"
    if "interpreter CRASHED" in header:
        return "crashed"
    if "pytest ERRORs" in header:
        return "errors"
    if "all tests passed" in header:
        return "nonzero"
    if "no tests ran" in header:
        return "none_ran"
    return "failed"


def _clean(line: str) -> str:
    """Drop the runner's box-drawing prefix (``  ║ ``) and the trailing whitespace."""
    return line.lstrip().removeprefix(_BOX).lstrip().rstrip()


def _first_error(output_lines: list[str]) -> str:
    """The first pytest ``E`` line in a file's failure output (whole line, not cut)."""
    for raw in output_lines:
        line = _clean(raw)
        if line.startswith("E ") and len(line) > 2:
            return line[2:].strip()
    return ""


def parse_log(text: str) -> dict[str, dict[str, object]]:
    """``{file: {"failed": n, "cause": str, "error": str}}`` for every failing file."""
    files: dict[str, dict[str, object]] = {}

    def record(path: str, *, failed: int = 0, cause: str = "", error: str = "") -> None:
        key = path.replace("\\", "/")
        row = files.setdefault(key, {"failed": 0, "cause": cause, "error": error})
        row["failed"] = max(int(row["failed"]), failed)
        if cause and not row["cause"]:
            row["cause"] = cause
        if error and not row["error"]:
            row["error"] = error

    bucket = ""
    section: str | None = None
    section_lines: list[str] = []

    def flush_section() -> None:
        nonlocal section, section_lines
        if section is not None:
            error = _first_error(section_lines)
            if error:
                record(section, error=error)
        section, section_lines = None, []

    for raw in text.splitlines():
        line = raw.rstrip()
        match = _BUCKET_RE.match(line)
        if match:
            flush_section()
            bucket = _bucket_name(match.group("header"))
            continue
        match = _SECTION_RE.match(line)
        if match:
            flush_section()
            section = match.group("path")
            continue
        if section is not None:
            section_lines.append(line)
            continue
        if not bucket:
            continue
        match = _ROW_RE.match(line)
        if not match:
            continue
        detail = (match.group("detail") or "").strip()
        count = _COUNT_RE.search(detail)
        record(match.group("path"), failed=int(count.group("n")) if count else 0,
               cause=bucket, error="" if count else detail)
    flush_section()
    return files


def render_markdown(files: dict[str, dict[str, object]]) -> str:
    rows = sorted(files.items(), key=lambda item: (-int(item[1]["failed"]), item[0]))
    out = ["| file | failed | cause | first error |", "|---|---:|---|---|"]
    for path, row in rows:
        error = str(row["error"]).replace("|", "\\|")
        out.append(f"| {path} | {row['failed']} | {row['cause']} | {error} |")
    out.append("")
    out.append(f"{len(rows)} failing file(s), {sum(int(r['failed']) for r in files.values())} test failure(s).")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="+", type=Path, help="runner log(s), e.g. .cache/win_final.log")
    parser.add_argument("--json", action="store_true", help="emit {file: count} JSON instead of a table")
    args = parser.parse_args(argv)
    merged: dict[str, dict[str, object]] = {}
    for log in args.logs:
        try:
            text = log.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            print(f"error: cannot read {log}: {exc}", file=sys.stderr)
            return 2
        for path, row in parse_log(text).items():
            current = merged.setdefault(path, {"failed": 0, "cause": "", "error": ""})
            current["failed"] = max(int(current["failed"]), int(row["failed"]))
            current["cause"] = str(current["cause"] or row["cause"])
            current["error"] = str(current["error"] or row["error"])
    print(json.dumps({p: int(r["failed"]) for p, r in sorted(merged.items())}, indent=2)
          if args.json else render_markdown(merged))
    return 0


if __name__ == "__main__":
    sys.exit(main())