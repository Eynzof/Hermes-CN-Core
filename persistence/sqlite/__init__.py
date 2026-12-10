"""SQLite backend for the persistence contracts.

The package's public names load every public module under it on first use, so each repository module's
``register_repository`` call runs before the first store handle is opened. Importing a private module (the holder,
the registry) loads only what that module imports.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from ._backend import (
        CAPABILITY_ATTRIBUTES, SQLiteBackend, SQLiteStore, register_repository, translated,
    )

__all__ = [
    "CAPABILITY_ATTRIBUTES",
    "SQLiteBackend",
    "SQLiteStore",
    "register_repository",
    "translated",
]


def _public_modules(paths: list[str], prefix: str) -> Iterator[str]:
    """Every public module under ``paths``, depth first by name. [CN-fork] P-118: asks the import system, because a
    frozen runtime has no source files to list."""
    for module in sorted(pkgutil.iter_modules(paths), key=lambda found: found.name):
        if module.name.startswith("_"):
            continue
        name = f"{prefix}.{module.name}"
        if module.ispkg:
            yield from _public_modules([os.path.join(path, module.name) for path in paths], name)
        else:
            yield name


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    for module in _public_modules(list(__path__), __name__):
        importlib.import_module(module)
    from . import _backend

    for public in __all__:
        globals()[public] = getattr(_backend, public)
    return globals()[name]
