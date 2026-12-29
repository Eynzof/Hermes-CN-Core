"""Hidden ``hermes __run-script`` worker (frozen runtime, #161).

The PyInstaller-frozen CN portable runtime ships no standalone ``python.exe`` — inside it
``sys.executable`` IS the Hermes CLI binary, so ``[sys.executable, script.py]`` would run
``hermes <script.py>`` and die with argparse's "invalid choice". The CLI's hidden
``__run-script`` subcommand dispatches here instead so a cron Python script still runs in a
child process with its own exit code, stdout/stderr and argv.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path


def main(args) -> None:
    """Run ``args.script`` as ``__main__`` with ``args.script_args`` as its argv."""
    script_path = str(Path(args.script).resolve())
    sys.argv = [script_path, *list(getattr(args, "script_args", None) or [])]
    sys.path.insert(0, str(Path(script_path).parent))
    runpy.run_path(script_path, run_name="__main__")
