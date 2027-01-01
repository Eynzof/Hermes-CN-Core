"""[CN-fork] P-240: install Hermes helpers in the frozen harness without consuming stdin."""

import argparse
import os
import runpy
import sys

from tools import browser_use_shot as shot


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--activate", default=shot.ACTIVATE_NEVER,
                        choices=(shot.ACTIVATE_NEVER, shot.ACTIVATE_ALWAYS, shot.ACTIVATE_IF_CLOUD))
    options, args = parser.parse_known_args()
    sys.argv = ["browser_harness.run", *args]
    os.environ.setdefault("BH_TELEMETRY", "0")
    from browser_harness import helpers  # health: allow PLC0415 -- configure telemetry before harness initialization

    shot.install(helpers, activate=options.activate)
    runpy.run_module("browser_harness.run", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
