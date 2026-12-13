"""The Windows long-tail report parser and its shrink-only ratchet."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ci"))

from check_windows_tail import diff
from windows_tail_report import parse_log, render_markdown

LOG = """\
▶ launching test runner
[ 10.0% | 1/~120 | ✓ 0 | ✗ 1] ✗ tests/hermes_cli/test_a.py (2✗, 3.0s)

  ╔╍ Failed: tests/hermes_cli/test_a.py ╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍
  ║ tests\\hermes_cli\\test_a.py:10: in test_one
  ║     assert 1 == 2
  ║ E AssertionError: assert 1 == 2
  ╚══════════════════════════════════════════════════════════

[ 20.0% | 2/~120 | ✓ 0 | ✗ 2] ✗ tests/tools/test_b.py (1✗, 1.0s)

=== Failure output ===
  --- tests/hermes_cli/test_a.py ---
  ================================== FAILURES ===================================
  E AssertionError: assert 1 == 2
  =================== 2 failed, 3 passed in 3.0s ===================

  --- tests/tools/test_b.py ---
  E RuntimeError: Could not determine home directory.

=== 2 files with test failures ===
  tests/hermes_cli/test_a.py  (2 tests failed)
  tests/tools/test_b.py  (1 test failed)
=== 1 file(s) that FAILED AT IMPORT/COLLECTION (0 tests ran) ===
  tests/tools/test_c.py  NameError: name 'Path' is not defined
=== 1 file where no tests ran (timeout before collection, pytest usage error, etc.) ===
  tests/tools/test_d.py
"""


def test_parses_each_failing_file_once_even_though_the_runner_prints_twice():
    files = parse_log(LOG)
    assert {p: row["failed"] for p, row in files.items()} == {
        "tests/hermes_cli/test_a.py": 2,
        "tests/tools/test_b.py": 1,
        "tests/tools/test_c.py": 0,
        "tests/tools/test_d.py": 0,
    }
    assert files["tests/tools/test_c.py"]["cause"] == "collect"
    assert files["tests/tools/test_d.py"]["cause"] == "none_ran"
    assert "NameError" in str(files["tests/tools/test_c.py"]["error"])


def test_first_error_comes_from_the_file_section_not_the_row():
    assert parse_log(LOG)["tests/hermes_cli/test_a.py"]["error"] == "AssertionError: assert 1 == 2"


def test_markdown_orders_by_count_then_path():
    table = render_markdown(parse_log(LOG))
    rows = [line for line in table.splitlines() if line.startswith("| tests/")]
    assert rows[0].startswith("| tests/hermes_cli/test_a.py | 2 |")
    assert table.endswith("4 failing file(s), 3 test failure(s).")


def test_ratchet_flags_growth_stale_entries_and_new_files():
    known = {"tests/a.py": 1, "tests/b.py": 1}
    problems = diff(known, {"tests/a.py": 2, "tests/c.py": 1})
    joined = "\n".join(problems)
    assert "new failing file" in joined and "tests/c.py" in joined
    assert "failure count grew" in joined and "tests/a.py" in joined
    assert "stale entry" in joined and "tests/b.py" in joined
    # A listed file that went green must be reported so the JSON and the appendix stay current.
    assert diff(known, {"tests/a.py": 1}) and "tests/b.py" in diff(known, {"tests/a.py": 1})[0]


def test_ratchet_is_silent_on_a_strict_subset():
    assert diff({"tests/a.py": 1}, {"tests/a.py": 1}) == []