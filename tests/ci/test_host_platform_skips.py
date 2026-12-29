"""Contract tests for scripts/ci/check_host_platform_skips.py.

The OS lanes are marker-driven: ``scripts/ci/list_os_marked_tests.py`` builds the file list from
``platforms(...)``, so a ``skipif(sys.platform == ...)`` is invisible to the lane it skips for and
nothing ever re-checks the skip. The guard is a ratchet over
``tests/fixtures/host_skipif_baseline.json``: existing marks are recorded, a file may not gain one,
and the baseline may be burned down but not silently overstated.

Each test drives the real checker CLI (subprocess) against a fresh per-test git fixture repo, so
the tests are order-independent.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check_host_platform_skips.py"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, env={**os.environ, **_GIT_ENV}, check=True, capture_output=True)


@pytest.fixture
def fixture_repo(tmp_path: Path) -> Path:
    """A fresh tracked git repo with one plain test file."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    return tmp_path


def _write(root: Path, relpath: str, body: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    _git(root, "add", relpath)


def _baseline(root: Path, files: dict[str, int]) -> None:
    fixture = root / "tests" / "fixtures" / "host_skipif_baseline.json"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text(json.dumps({"files": files}), encoding="utf-8")
    _git(root, "add", "tests/fixtures/host_skipif_baseline.json")


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _check(root: Path, *args: str) -> tuple[int, str]:
    proc = _run(root, *args)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


SKIP_WIN = '''\
import sys
import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_x():
    pass
'''


def test_platforms_marker_is_the_supported_form(fixture_repo: Path) -> None:
    _write(fixture_repo, "tests/test_x.py", 'import pytest\n\n\n@pytest.mark.platforms("posix")\ndef test_x():\n    pass\n')
    code, output = _check(fixture_repo)
    assert code == 0, output
    assert "none new" in output


def test_new_host_skipif_fails_with_its_site(fixture_repo: Path) -> None:
    _write(fixture_repo, "tests/test_x.py", SKIP_WIN)
    code, output = _check(fixture_repo)
    assert code == 1, output
    assert "tests/test_x.py:5: host skipif" in output
    assert 'platforms("posix")' in output


def test_baseline_entry_allows_a_recorded_mark(fixture_repo: Path) -> None:
    _write(fixture_repo, "tests/test_x.py", SKIP_WIN)
    _baseline(fixture_repo, {"tests/test_x.py": 1})
    code, output = _check(fixture_repo)
    assert code == 0, output


def test_a_file_may_not_gain_a_second_mark_over_its_baseline(fixture_repo: Path) -> None:
    _write(fixture_repo, "tests/test_x.py", SKIP_WIN + SKIP_WIN.split("\n\n", 1)[1])
    _baseline(fixture_repo, {"tests/test_x.py": 1})
    code, output = _check(fixture_repo)
    assert code == 1, output
    assert "baseline allows 1" in output


def test_burned_down_baseline_is_an_advisory_not_a_failure(fixture_repo: Path) -> None:
    _baseline(fixture_repo, {"tests/test_x.py": 2})
    code, output = _check(fixture_repo)
    assert code == 0, output
    assert "burn-down not recorded" in output


def test_strict_baseline_turns_the_advisory_into_a_failure(fixture_repo: Path) -> None:
    _baseline(fixture_repo, {"tests/test_x.py": 2})
    code, output = _check(fixture_repo, "--strict-baseline")
    assert code == 1, output
    assert "stale baseline" in output


def test_print_baseline_reports_the_current_counts(fixture_repo: Path) -> None:
    _write(fixture_repo, "tests/test_x.py", SKIP_WIN)
    proc = _run(fixture_repo, "--print-baseline")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["files"] == {"tests/test_x.py": 1}


def test_opt_out_comment_on_the_line_above_is_honoured(fixture_repo: Path) -> None:
    body = SKIP_WIN.replace(
        "@pytest.mark.skipif",
        "# host-skip: ok — needs a real CRLF file, not a lane marker\n@pytest.mark.skipif",
    )
    _write(fixture_repo, "tests/test_x.py", body)
    code, output = _check(fixture_repo)
    assert code == 0, output


def test_os_name_condition_is_counted_and_xfail_is_not(fixture_repo: Path) -> None:
    _write(
        fixture_repo,
        "tests/test_x.py",
        'import os\nimport pytest\n\n\n@pytest.mark.skipif(os.name == "nt", reason="posix")\ndef test_x():\n    pass\n',
    )
    code, output = _check(fixture_repo)
    assert code == 1, output
    assert "tests/test_x.py:5" in output

    _write(
        fixture_repo,
        "tests/test_x.py",
        'import sys\nimport pytest\n\n\n@pytest.mark.xfail(sys.platform == "win32", reason="known")\ndef test_x():\n    pass\n',
    )
    code, output = _check(fixture_repo)
    assert code == 0, output


def test_production_files_are_out_of_scope(fixture_repo: Path) -> None:
    """Only ``tests/`` is scanned: ``sys.platform`` branches in the product are the product's."""
    _write(fixture_repo, "tools/win_only.py", 'import sys\n\nif sys.platform == "win32":\n    X = 1\n')
    code, output = _check(fixture_repo)
    assert code == 0, output


def test_empty_inventory_fails_closed(fixture_repo: Path) -> None:
    _git(fixture_repo, "rm", "-r", "--cached", "-q", "tests")
    code, output = _check(fixture_repo)
    assert code == 2, output
    assert "refusing to pass an empty inventory" in output


def test_unparseable_test_file_fails_closed(fixture_repo: Path) -> None:
    _write(fixture_repo, "tests/test_broken.py", "def test_x(:\n")
    code, output = _check(fixture_repo)
    assert code == 2, output
    assert "cannot parse" in output