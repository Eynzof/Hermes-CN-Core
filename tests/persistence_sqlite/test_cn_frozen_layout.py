"""[CN-fork] P-118: the SQLite backend must be discoverable without source files on disk."""
from __future__ import annotations

from pathlib import Path

import persistence.sqlite as sqlite_backend


def test_discovery_matches_the_public_source_files():
    root = Path(sqlite_backend.__file__).parent
    expected = set()
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).with_suffix("").parts
        if not any(part.startswith("_") for part in parts):
            expected.add(".".join((sqlite_backend.__name__, *parts)))
    found = list(sqlite_backend._public_modules(list(sqlite_backend.__path__), sqlite_backend.__name__))
    assert len(found) == len(set(found)) and set(found) == expected


def test_every_persistence_folder_is_a_regular_package():
    # PyInstaller's collect_submodules silently skips a folder without __init__.py.
    root = Path(sqlite_backend.__file__).parents[1]
    assert [str(d) for d in sorted({p.parent for p in root.rglob("*.py")}) if not (d / "__init__.py").is_file()] == []
