"""Select a user replacement for the frozen runtime's Edge speech provider."""
import importlib
from importlib.machinery import PathFinder
import logging
from pathlib import Path
import sys

from hermes_constants import get_default_hermes_root


def override_folder() -> Path:
    return get_default_hermes_root() / "overrides" / "python" / "edge_tts"


class _EdgeFinder:
    def __init__(self, folder: Path):
        self.folder = folder

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "edge_tts":
            return PathFinder.find_spec(fullname, [str(self.folder.parent)])
        return None


def load_override() -> None:
    """Select only edge_tts. Its nested imports follow the package's own path."""
    folder = override_folder()
    if not (folder / "__init__.py").is_file():
        return
    finder = _EdgeFinder(folder)
    sys.meta_path.insert(0, finder)
    try:
        importlib.import_module("edge_tts")
    except Exception as exc:
        # A failed __init__ can leave successfully loaded submodules behind.
        for name in tuple(sys.modules):
            if name == "edge_tts" or name.startswith("edge_tts."):
                del sys.modules[name]
        logging.getLogger(__name__).warning("Edge 朗读替换组件加载失败，将使用随包版本：%s", exc)
    finally:
        sys.meta_path.remove(finder)


def provider_location() -> str:
    module = sys.modules.get("edge_tts")
    if module and Path(module.__file__).resolve().parent == override_folder().resolve():
        return f"用户替换组件（{module.__file__}）"
    return "随包组件"
