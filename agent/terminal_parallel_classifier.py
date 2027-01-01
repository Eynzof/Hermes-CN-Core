"""Strict allowlist admission for concurrent read-only ``terminal`` calls.

Unlike OpenCode (where every shell command is forked concurrently), Hermes tracks
persistent session cwd and shares build directories, so ``terminal`` is admitted
to a parallel segment ONLY for pure, non-mutating inspection commands and
side-effect-free test runners — never for shell chains, redirections, subshells,
``cd``, background/PTY/interactive continuations, package installs or shared
``target/`` builders (mvn / gradle / cargo). Every admitted call is still scoped
as a *reader* of its ``workdir`` by the path-overlap planner, so it never overlaps
an overlapping ``write_file`` / ``patch`` writer. ``terminal.parallel_read_only:
false`` in config.yaml restores the serial barrier immediately.
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Mapping

_MAX_COMMAND_CHARS = 2_000

# Shell operators / substitutions that can chain commands, write files or hide
# commands from token analysis. ``2>&1`` (fd merge, no file write) is removed first.
_SHELL_META_RE = re.compile(r"[|;&<>`\n\r]|\$\(")
_ENV_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=[A-Za-z0-9_./:=+-]*\Z")
_SAFE_ENV_PREFIXES = ("LC_",)
_SAFE_ENV_NAMES = frozenset({
    "CI", "NO_COLOR", "FORCE_COLOR", "TERM", "TZ", "LANG", "COLUMNS", "LINES",
    "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    "GIT_OPTIONAL_LOCKS", "GIT_TERMINAL_PROMPT", "GIT_NO_PAGER", "GIT_FLUSH",
    "NODE_NO_WARNINGS",
})
_PYTHON_NAME_RE = re.compile(r"python\d*(?:\.\d+)?\Z")

_READ_ONLY_SIMPLE = frozenset({"ls", "stat", "wc", "pwd", "which", "where"})
_GIT_READ_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "branch", "rev-parse", "ls-files",
    "describe", "rev-list", "shortlog", "blame", "merge-base",
})
_GIT_BRANCH_SAFE_FLAGS = frozenset({
    "--list", "-l", "--all", "-a", "--remotes", "-r", "-v", "-vv",
    "--verbose", "--show-current", "--ignore-case", "-i",
})
_GIT_WRITE_FLAGS = frozenset({"--ext-diff"})
_FOREGROUND_MODES = frozenset({"run", "execute", "foreground"})


def _has_blocking_call_flags(args: Mapping[str, Any]) -> bool:
    if args.get("background") or args.get("interactive") or args.get("pty"):
        return True
    if args.get("promote_on_timeout") or args.get("notify") or args.get("notify_on_complete"):
        return True
    if args.get("process_id") or args.get("wait_for_pattern") or args.get("inactivity_timeout"):
        return True
    mode = args.get("mode")
    if mode is not None and str(mode).strip() and str(mode).strip() not in _FOREGROUND_MODES:
        return True
    return False


def _has_write_redirect_or_bad_git_flag(flags: list[str]) -> bool:
    for a in flags:
        if a == "--output" or a.startswith("--output=") or a in _GIT_WRITE_FLAGS:
            return True
    return False


def _git_branch_flag_ok(arg: str) -> bool:
    return arg in _GIT_BRANCH_SAFE_FLAGS or arg.startswith("--sort=") or arg.startswith("--format=")


def _git_branch_list_only(flags: list[str]) -> bool:
    return all(_git_branch_flag_ok(a) for a in flags)


def _git_read_only(rest: list[str]) -> bool:
    if not rest:
        return False
    sub, flags = rest[0], rest[1:]
    if sub == "--version":
        return not flags
    if sub not in _GIT_READ_SUBCOMMANDS or _has_write_redirect_or_bad_git_flag(flags):
        return False
    if sub == "branch":
        return _git_branch_list_only(flags)
    return True


def _test_flags_safe(flags: list[str]) -> bool:
    return not any(a == "--basetemp" or a.startswith("--basetemp=") for a in flags)


def _version_only(bare: str, rest: list[str]) -> bool | None:
    """True/False when *bare* is a known version-query program, else None (not a version query)."""
    allowed: tuple[str, ...] | None = None
    if bare in ("python", "py") or _PYTHON_NAME_RE.fullmatch(bare):
        allowed = ("--version", "-V")
    elif bare == "node":
        allowed = ("--version", "-v")
    elif bare == "java":
        allowed = ("-version",)
    if allowed is None or not rest or rest[0] not in allowed:
        return None
    return len(rest) == 1


def _python_module_command(bare: str, rest: list[str]) -> bool:
    if bare != "python" and not _PYTHON_NAME_RE.fullmatch(bare):
        return False
    if len(rest) < 2 or rest[0] != "-m":
        return False
    module = rest[1]
    if module not in ("pytest", "unittest"):
        return False
    return _test_flags_safe(rest[2:])


def _tokens_allowed(tokens: list[str]) -> bool:
    prog = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    bare = prog.removesuffix(".exe")
    rest = tokens[1:]
    ver = _version_only(bare, rest)
    if ver is not None:
        return ver
    if bare in _READ_ONLY_SIMPLE:
        return True
    if bare == "git":
        return _git_read_only(rest)
    if bare in ("pytest", "py.test"):
        return _test_flags_safe(rest)
    if _python_module_command(bare, rest):
        return True
    if bare == "node" and rest and rest[0] == "--test":
        return not any(a.startswith("--test-reporter-destination") or a in ("-e", "--eval", "-p", "--print") for a in rest[1:])
    return False


def is_parallel_safe_terminal_command(args: Mapping[str, Any]) -> bool:
    """True iff *args* describes one simple, read-only foreground terminal command."""
    if not isinstance(args, Mapping) or _has_blocking_call_flags(args):
        return False
    command = args.get("command")
    if not isinstance(command, str):
        return False
    if not command.strip() or len(command) > _MAX_COMMAND_CHARS:
        return False
    if _SHELL_META_RE.search(command.replace("2>&1", "")):
        return False
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return False
    while tokens and (m := _ENV_ASSIGN_RE.fullmatch(tokens[0])):
        name = m.group(1)
        if name not in _SAFE_ENV_NAMES and not name.startswith(_SAFE_ENV_PREFIXES):
            return False
        tokens = tokens[1:]
    return bool(tokens) and _tokens_allowed(tokens)


def terminal_parallel_read_only_enabled(config: Any = None) -> bool:
    """``terminal.parallel_read_only`` (default True), read from the active profile's config."""
    try:
        if config is None:
            from hermes_cli.config import load_config_readonly
            config = load_config_readonly()
        terminal = config.get("terminal") if isinstance(config, Mapping) else None
        value = terminal.get("parallel_read_only", True) if isinstance(terminal, Mapping) else True
        return value if isinstance(value, bool) else True
    except Exception:  # health: allow BLE001 -- config backend hiccup keeps the conservative classifier's default
        return True


__all__ = ["is_parallel_safe_terminal_command", "terminal_parallel_read_only_enabled"]
