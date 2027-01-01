"""Select replaceable Desktop packages. The no-argument API still selects Edge TTS."""

import importlib.util
import logging
import sys
from pathlib import Path

from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)
COMPONENTS = {"edge_tts": "Edge 朗读", "telegram": "Telegram 组件"}


def override_folder(package: str = "edge_tts") -> Path:
    return get_default_hermes_root() / "overrides" / "python" / package


def _loaded_override(package: str) -> str | None:
    path = getattr(sys.modules.get(package), "__file__", None)
    if path and Path(path).resolve().parent == override_folder(package).resolve():
        return path
    return None


def _pop_package(package: str) -> dict:
    return {
        name: sys.modules.pop(name)
        for name in tuple(sys.modules)
        if name == package or name.startswith(package + ".")
    }


def load_override(package: str = "edge_tts") -> None:
    """Load one package at startup without making its siblings importable."""
    label = COMPONENTS[package]
    init = override_folder(package) / "__init__.py"
    if not init.is_file() or _loaded_override(package):
        return
    # The hook runs before provider imports. Keep any prior bindings intact on
    # failure, including children whose imports succeeded before __init__ failed.
    previous = _pop_package(package)
    try:
        spec = importlib.util.spec_from_file_location(package, init)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load {init}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:
        _pop_package(package)
        sys.modules.update(previous)
        logger.debug("Could not import %s from %s", package, init, exc_info=True)
        logger.warning("%s 的替换组件加载失败，将使用随包版本（%s）", label, exc)


def provider_location(package: str = "edge_tts") -> str:
    path = _loaded_override(package)
    return f"用户替换组件（{path}）" if path else "随包组件"
