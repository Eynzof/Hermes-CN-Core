"""Verify disk-based built-in discovery using the packaged executable."""
import sys

from tools.registry import build_tool_index

assert getattr(sys, "frozen", False), "Run this smoke test with the frozen runtime"
index = build_tool_index()
required = {"clarify", "terminal", "read_file", "cronjob"}
missing = required - index["tool_to_module"].keys()
assert not missing, f"Packaged built-in tools are missing: {sorted(missing)}"
print(f"Frozen built-in discovery OK: {len(index['tool_to_module'])} tools")

# #620: the DDGS search worker runs in a child process. In the frozen runtime
# that child must start through ``__run-script``; a canned test hook keeps this
# offline while still exercising the real spawn path.
import plugins.web.ddgs.provider as ddgs_provider

ddgs_provider._test_hook = "success"
try:
    hits = ddgs_provider._run_ddgs_search_bounded("hermes", 1)
finally:
    ddgs_provider._test_hook = None
assert hits and hits[0].get("url") == "https://example.com", f"DDGS worker smoke failed: {hits!r}"
print("Frozen DDGS worker spawn OK")

