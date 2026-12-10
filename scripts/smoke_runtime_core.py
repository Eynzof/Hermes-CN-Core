"""[CN-fork] P-118: fail the runtime build if first-party modules or the session store are missing from it.

PyInstaller drops a folder without ``__init__.py`` from ``--collect-submodules`` silently. v0.23 keeps most SQLite
repositories in such folders, so a runtime that passed every other check could not store a session.

Run from a source checkout: ``HERMES_HOME=<empty dir> <runtime> __run-script scripts/smoke_runtime_core.py``.
"""
import importlib.util
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    "acp_adapter", "agent", "approval", "bots", "browser", "cron", "gateway", "hermes_agent", "hermes_cli",
    "hermes_platform", "persistence", "pm", "providers", "session_rules", "speech", "terminal_backends", "tools",
    "tui_gateway", "utils",
)
# Root modules nothing in the runtime imports: developer tools and names kept for source installs.
NOT_SHIPPED = {
    "batch_runner", "conftest", "extract_config", "hermes_compress", "hermes_random", "hermes_sqlite",
    "hermes_state_registry", "setup", "toolset_distributions", "trajectory_compressor",
}


def source_modules():
    for path in sorted(ROOT.glob("*.py")):
        if path.stem not in NOT_SHIPPED:
            yield path.stem
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            parts = path.relative_to(ROOT).with_suffix("").parts
            yield ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def present(module):
    if module in sys.modules:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        return False


if getattr(sys, "frozen", False):
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() not in (ROOT, ROOT / "scripts")]
modules = list(source_modules())
missing = [module for module in modules if not present(module)]
assert not missing, f"{len(missing)} first-party modules are not in the runtime: {missing}"
print(f"First-party modules OK: {len(modules)}")

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.backend import PersistenceStore
from persistence_assembly import open_persistence, profile_scope

TEXT = "会话历史搜索 session history"
with open_persistence(profile_scope(), eager=True) as store:
    absent = [name for name in inspect.get_annotations(PersistenceStore) if not hasattr(store, name)]
    assert not absent, f"repositories missing from the session store: {absent}"
    store.sessions.create(NewSession(session_id="runtime-smoke", source="cli"))
    store.messages.append("runtime-smoke", NewMessage(role="user", content=TEXT))
with open_persistence(profile_scope(), eager=True) as store:
    rows = store.messages.read_conversation("runtime-smoke")
    assert [row.content for row in rows] == [TEXT], rows
    assert store.search.search_messages("历史搜索"), "full-text search found nothing"
print("Session store OK: write, reopen, read, search")

from agent.i18n import t

# Without the bundled catalogs every CLI and gateway message shows its key instead of its text.
assert t("cli.session.exit_resume_hint", lang="zh") == "恢复此会话：", t("cli.session.exit_resume_hint", lang="zh")
print("Translations OK")
