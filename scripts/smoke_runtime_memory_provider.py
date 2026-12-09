"""[CN-fork] Install a configured memory provider the way the frozen runtime does on first use.

Since v0.23 the memory providers left core for catalog plugins: a fresh home whose ``memory.provider``
names one has nothing installed until agent init's ``memory_provider_migration.recover_at_startup``
installs it (served from the bundled ``cn_plugin_mirror`` at the catalog pin). Run through the frozen
binary's ``__run-script`` with ``HERMES_SMOKE_MEMORY_PROVIDER`` set; ``hermes memory status`` then has
to report the plugin installed.
"""
import os
import sys

from hermes_cli.memory_provider_migration import recover_at_startup

assert getattr(sys, "frozen", False), "Run this smoke test with the frozen runtime"
name = os.environ["HERMES_SMOKE_MEMORY_PROVIDER"]
assert recover_at_startup(name, say=print), f"memory provider {name!r} was not installed"
print(f"Frozen memory provider install OK: {name}")
