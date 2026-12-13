"""The ruff config targets the interpreter this tree actually runs on.

ruff's version-gated autofixes (UP037 strips annotation quotes, UP017/UP006/UP007 swap in newer
spellings) are safe only for ``target-version`` and newer, so the target must be the minor the
shipped source is written for: ``.python-version``. The tree carries PEP 810 ``lazy import``
(3.15 grammar), which a lower target cannot even parse.

``requires-python`` stays at the 3.11 floor for one reason only: an install still on an older
minor must be able to run ``hermes update`` and be moved forward. That bridge is protected where
it matters -- ``scripts/ci/check_lazy_import_floor.py`` keeps the updater's parse closure eager and
3.11-parseable -- not by lowering ruff's target over the whole tree.
"""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_ruff_target_is_the_runtime_python():
    runtime = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    major, minor = runtime.split(".")[:2]
    ruff = tomllib.loads((ROOT / "ruff.toml").read_text(encoding="utf-8"))
    assert ruff["target-version"] == f"py{major}{minor}", (
        f"ruff target-version {ruff['target-version']!r} is not the runtime minor {runtime!r}: "
        "its autofixes would emit syntax this tree's interpreter cannot parse")


def test_requires_python_still_admits_the_updater_bridge():
    """The 3.11 floor is the updater bridge; if it moves, the parse-floor guard must move too."""
    floor = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["requires-python"]
    major, minor = re.search(r">=\s*(\d+)\.(\d+)", floor).groups()
    assert (int(major), int(minor)) <= (3, 11), floor
    assert (ROOT / "scripts/ci/check_lazy_import_floor.py").is_file()
