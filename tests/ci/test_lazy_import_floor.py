"""Contract tests for scripts/ci/check_lazy_import_floor.py.

``lazy import`` is 3.15 syntax, and ``requires-python`` keeps a 3.11 floor so an old install can
still run ``hermes update``. The old updater imports the NEW tree's updater closure on the OLD
interpreter after the checkout swap, so one lazy import inside that closure is a ``SyntaxError``
that bricks every update from 3.11-3.14. The guard has to be red on both sides of that contract:
it must FAIL when a closure file goes lazy, PASS when only non-closure files do, and fail closed
(exit 2) rather than scanning nothing when the inventory or the frozen surface cannot be read.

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
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check_lazy_import_floor.py"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, env={**os.environ, **_GIT_ENV}, check=True, capture_output=True)


def _surface(root: Path, paths: list[str]) -> None:
    """Write the frozen old-updater surface with *paths* as the seed."""
    surface = root / "tests" / "compat" / "old_updater_surface.json"
    surface.parent.mkdir(parents=True, exist_ok=True)
    surface.write_text(
        json.dumps(
            {
                "stats": {
                    "tree": {"files_analyzed": paths, "entrypoint_paths": []},
                    "history": {"files_analyzed": [], "entrypoint_paths": []},
                }
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def fixture_repo(tmp_path: Path) -> Path:
    """A fresh minimal tracked git repo per test (``git add`` is enough: the inventory is the index)."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    _surface(tmp_path, ["app.py"])
    _git(tmp_path, "add", "-A")
    return tmp_path


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _write(root: Path, relpath: str, body: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    _git(root, "add", relpath)


def _check(root: Path) -> tuple[int, str]:
    proc = _run(root)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def test_tracked_lazy_import_outside_the_floor_passes(fixture_repo: Path) -> None:
    _write(fixture_repo, "outside.py", "lazy import json\n")

    code, output = _check(fixture_repo)

    assert code == 0, output
    assert "none lazy" in output


def test_lazy_import_in_a_seeded_file_fails(fixture_repo: Path) -> None:
    _write(fixture_repo, "app.py", "lazy import json\nx = 1\n")

    code, output = _check(fixture_repo)

    assert code == 1, output
    assert "app.py:1" in output


def test_module_level_transitive_import_is_part_of_the_floor(fixture_repo: Path) -> None:
    """``app.py`` imports ``helper.py`` at module scope: the updater parses helper.py too."""
    _write(fixture_repo, "helper.py", "VALUE = 1\n")
    _write(fixture_repo, "app.py", "import helper\n")
    _write(fixture_repo, "helper.py", "lazy import json\nVALUE = 1\n")

    code, output = _check(fixture_repo)

    assert code == 1, output
    assert "helper.py:1" in output
    assert "via seed -> helper" in output  # the chain names how the updater reaches the file


def test_function_level_import_is_not_part_of_the_floor(fixture_repo: Path) -> None:
    """A call-time import defers the syntax error past the swap, so it is not an edge."""
    _write(fixture_repo, "helper.py", "lazy import json\nVALUE = 1\n")
    _write(fixture_repo, "app.py", "def load():\n    import helper\n    return helper\n")

    code, output = _check(fixture_repo)

    assert code == 0, output


def test_relative_import_chain_is_followed(fixture_repo: Path) -> None:
    _write(fixture_repo, "pkg/__init__.py", "")
    _write(fixture_repo, "pkg/inner.py", "lazy from json import dumps\n")
    _write(fixture_repo, "pkg/app.py", "from . import inner\n")
    _surface(fixture_repo, ["pkg/app.py"])

    code, output = _check(fixture_repo)

    assert code == 1, output
    assert "pkg/inner.py:1" in output


def test_parent_package_init_is_part_of_the_floor(fixture_repo: Path) -> None:
    """Importing ``pkg.inner`` executes ``pkg/__init__.py`` first, so it is on the 3.11 path."""
    _write(fixture_repo, "pkg/__init__.py", "lazy import json\n")
    _write(fixture_repo, "pkg/inner.py", "VALUE = 1\n")
    _write(fixture_repo, "app.py", "from pkg.inner import VALUE\n")
    _write(fixture_repo, "app.py", "from pkg.inner import VALUE\n")

    code, output = _check(fixture_repo)

    assert code == 1, output
    assert "pkg/__init__.py:1" in output


def test_print_closure_lists_the_seed_and_its_edges(fixture_repo: Path) -> None:
    _write(fixture_repo, "helper.py", "VALUE = 1\n")
    _write(fixture_repo, "app.py", "import helper\n")

    proc = _run(fixture_repo, "--print-closure")

    assert proc.returncode == 0, proc.stderr
    listed = {line.split("\t", 1)[0] for line in proc.stdout.splitlines()}
    assert {"app.py", "helper.py"} <= listed


def test_missing_surface_fails_closed(fixture_repo: Path) -> None:
    (fixture_repo / "tests" / "compat" / "old_updater_surface.json").unlink()
    _git(fixture_repo, "add", "-A")

    code, output = _check(fixture_repo)

    assert code == 2, output
    assert "surface" in output


def test_empty_surface_seed_fails_closed(fixture_repo: Path) -> None:
    _surface(fixture_repo, [])
    _git(fixture_repo, "add", "-A")

    code, output = _check(fixture_repo)

    assert code == 2, output


def test_missing_git_inventory_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    _surface(tmp_path, ["app.py"])

    code, output = _check(tmp_path)

    assert code == 2, output


def test_empty_inventory_fails_closed(fixture_repo: Path) -> None:
    for name in ("app.py", "tests/test_x.py"):
        (fixture_repo / name).unlink()
    _git(fixture_repo, "add", "-A")

    code, output = _check(fixture_repo)

    assert code == 2, output
    assert "empty inventory" in output


def test_unparseable_tracked_file_fails_closed(fixture_repo: Path) -> None:
    _write(fixture_repo, "app.py", "def broken(:\n")

    code, output = _check(fixture_repo)

    assert code == 2, output
    assert "cannot parse" in output


def test_real_repo_is_clean() -> None:
    """The checkout itself: the guard is blocking, so it must be green on this tree."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "none lazy" in proc.stdout