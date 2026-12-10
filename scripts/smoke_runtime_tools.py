"""Verify disk-based built-in discovery using the packaged executable."""
import sys

# [CN-fork] v0.23 replaced build_tool_index() with discover_builtin_tools() + the global registry, and
# renamed the cron tool to cronjob_manage.
from tools.registry import discover_builtin_tools, registry

assert getattr(sys, "frozen", False), "Run this smoke test with the frozen runtime"
modules = discover_builtin_tools()
names = {entry.name for entry in registry.get_all_entries()}
required = {"clarify", "terminal", "read_file", "cronjob_manage"}
missing = required - names
assert not missing, f"Packaged built-in tools are missing: {sorted(missing)}"
print(f"Frozen built-in discovery OK: {len(names)} tools from {len(modules)} modules")

# #620: the DDGS search worker runs in a child process. In the frozen runtime
# that child must start through ``__run-script``; a canned test hook keeps this
# offline while still exercising the real spawn path.
import plugins.web.ddgs.provider as ddgs_provider

# [CN-fork] v0.23's worker keeps only the "sleep" / "gil" / "empty" hooks; "empty" returns an ok envelope
# with no results, which still proves the frozen child started through ``__run-script`` and answered.
ddgs_provider._test_hook = "empty"
try:
    hits = ddgs_provider._run_ddgs_search_bounded("hermes", 1)
finally:
    ddgs_provider._test_hook = None
assert hits == [], f"DDGS worker smoke failed: {hits!r}"
print("Frozen DDGS worker spawn OK")

