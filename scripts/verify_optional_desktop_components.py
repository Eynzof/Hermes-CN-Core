"""Check the optional component layout in the actual stable frozen runtime."""
from importlib import import_module
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
import sys

import edge_tts

root = Path(sys._MEIPASS)
assert version("edge-tts") == "7.3.1"
source = Path(edge_tts.__file__)
assert source.suffix == ".py" and source.is_file() and source.is_relative_to(root)
for name in ("hindsight_client", "hindsight_client_api", "aiohttp_retry"):
    assert find_spec(name) is None, name
for name in ("aiohttp", "pydantic", "dateutil", "typing_extensions", "urllib3"):
    import_module(name)
assert (root / "legal/edge-tts/GPL-3.0.txt").is_file()
assert (root / "tools/hindsight-wheels.json").is_file()
