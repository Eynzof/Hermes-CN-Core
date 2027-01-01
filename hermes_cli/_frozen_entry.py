"""[CN-fork] P-119: what the frozen runtime does when it is started as if it were a Python interpreter.

In the PyInstaller build ``sys.executable`` is the Hermes CLI. Upstream starts helper processes with
``[sys.executable, "-m", module]``, ``[sys.executable, "-I", "-c", code]`` or ``[sys.executable, script]``. Reading
those as CLI arguments is worse than failing: the CLI runs its boot steps before argparse rejects them, and a boot step
that starts such a helper then repeats without end.

``hermes_cli._frozen_main`` calls ``dispatch`` before it imports the CLI. It runs the modules and scripts listed
here, refuses every other interpreter command line with exit status 2, and leaves CLI arguments alone. Stdlib only.
"""

from __future__ import annotations

import os
import re
import sys

# Modules Hermes starts as ``-m <module>``. Each one boots its own dependencies.
# [CN-fork] P-240: the harness starts its own daemon and re-enters run for video review.
_BROWSER_WORKERS = frozenset({"browser_harness.run", "browser_harness.daemon", "tools.browser_use_worker"})
WORKER_MODULES = frozenset({
    *_BROWSER_WORKERS,
    "agent.managed_worker",
    "bots.dm_delivery",
    "cron.scheduler",
    "cron.script_reader",  # [CN-fork] P-210: lifecycle_guard isolated script reader
    "gateway.cgroup_cleanup",
    "gateway.systemd_stop_mark",
    "hermes_cli._frozen_snippet",
    "hermes_cli.kanban_worker_client",
    "hermes_cli.local_runtime.devices",
    "hermes_cli.plugin_host_child",
    "hermes_constants_scratch_detach",
    "plugins.web.ddgs._search_worker",  # [CN-fork] P-225: preserve the parent's sanitized worker environment
    "tui_gateway.compute_host",
    "tui_gateway.slash_worker",
})
# The Ink TUI's Python helpers, shipped beside its ``entry.js``.
TUI_HELPERS = frozenset({"gateway_bootstrap.py", "clipboard_image.py"})

# Interpreter options the Hermes CLI does not have (``-m``, ``-c``, ``-q``, ``-s`` and ``-v`` are also CLI options).
_FLAGS = frozenset({"-I", "-S", "-B", "-E", "-P", "-O", "-OO", "-b", "-bb", "-u"})
_VALUE_FLAGS = ("-X", "-W")
_FIRST_PARTY = frozenset({
    "acp_adapter", "agent", "approval", "bots", "browser", "cron", "gateway", "hermes_agent", "hermes_cli",
    "hermes_platform", "persistence", "pm", "providers", "session_rules", "speech", "terminal_backends", "tools",
    "tui_gateway", "utils",
})
# Other tools' modules started with a bare ``-m``; no model has such a name.
_TOOL_MODULES = frozenset({
    "ensurepip", "pip", "piper.download_voices", "playwright", "uv", "venv", "zipfile",
})
_CODE = re.compile(r"(import|from) [^;]*;|import \w+\.\w|from [\w.]+ import ")
_MULTIPROCESSING = ("from multiprocessing.", "import sys; from multiprocessing.")


def _refuse(what: str) -> None:
    sys.stderr.write(f"hermes: this build has no Python interpreter; refused to run {what}\n")
    raise SystemExit(2)


def _is_code(text: str) -> bool:
    """Whether the value of ``-c`` is Python source rather than the session name ``hermes -c <name>`` takes."""
    # A bare stdlib import is code too, while "import notes" can name a session.
    return ("\n" in text or _CODE.match(text) is not None
            or text.startswith("import ") and text[7:].strip() in sys.stdlib_module_names)


def _is_scratch_trampoline(text: str) -> bool:
    try:
        from hermes_constants_scratch_detach import _TRAMPOLINE
    except Exception:
        return False
    return text == _TRAMPOLINE


def _tui_helper(path: str) -> bool:
    runtime_root = os.path.dirname(os.path.realpath(sys.executable))
    folder = os.path.join(runtime_root, "tui", "dist", "scripts")
    real = os.path.realpath(path)
    return os.path.basename(real) in TUI_HELPERS and os.path.normcase(os.path.dirname(real)) == os.path.normcase(folder)


def dispatch() -> None:
    """Run or refuse an interpreter command line; return for a CLI one (``-m hermes_cli.main`` becomes one)."""
    args = sys.argv[1:]
    if "--multiprocessing-fork" in args[:2]:
        return _multiprocessing_child()
    position = 0
    while position < len(args):
        if args[position] in _FLAGS:
            position += 1
        elif args[position] in _VALUE_FLAGS:
            position += 2
        elif args[position].startswith("-X"):
            position += 1
        else:
            break
    as_interpreter = position > 0
    rest = args[position:]
    head, value = (rest + ["", ""])[:2]
    if head == "-m" and value == "hermes_cli.main":
        sys.argv[1:] = rest[2:]
    elif head == "-m" and value in WORKER_MODULES:
        import runpy
        if value in _BROWSER_WORKERS:
            # The detached telemetry sender uses -c. The bundled package updates only with Hermes.
            os.environ.setdefault("BH_TELEMETRY", "0")
            os.environ.setdefault("BH_UPDATE_CHECK", "0")
        sys.argv = [value, *rest[2:]]
        runpy.run_module(value, run_name="__main__", alter_sys=True)
        raise SystemExit(0)
    elif head == "-m" and (as_interpreter or value in _TOOL_MODULES or value.partition(".")[0] == "browser_harness"
                          or value.partition(".")[0] in _FIRST_PARTY and "." in value):
        _refuse(f"module {value!r}")
    elif head == "-c" and value.startswith(_MULTIPROCESSING):
        _multiprocessing_child()
    elif head == "-c" and _is_scratch_trampoline(value):
        # The scratch prune's hand-to-init intermediate (hermes_constants_scratch_detach): fork, then exec the
        # real child, which is ``-m hermes_constants_scratch_detach`` here. Only this exact snippet runs.
        sys.argv = ["-c", *rest[2:]]
        exec(compile(value, "<scratch-trampoline>", "exec"), {"__name__": "__main__"})
        raise SystemExit(0)
    elif head == "-c" and (as_interpreter or _is_code(value)):
        _refuse("inline code")
    elif head.endswith(".py") and _tui_helper(head):
        import runpy
        sys.argv = rest
        runpy.run_path(head, run_name="__main__")
        raise SystemExit(0)
    elif as_interpreter or head.endswith(".py"):
        _refuse(f"{head!r}" if head else "an interactive interpreter")


def _multiprocessing_child() -> None:
    import multiprocessing
    multiprocessing.freeze_support()  # PyInstaller's version runs the child and exits
    _refuse("a multiprocessing helper")
