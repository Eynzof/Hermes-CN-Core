"""Pre-execution validation for terminal commands that cannot work as written.

hermes_defection.md H-6 (42 tool failures, 10.6% of calls): a third of them were commands that
were doomed *before* the shell ran them — a Windows path list pasted into a `VAR=value;cmd` segment
(bash reads `;` as a command separator, so `.bench-tmp` became the command), Maven's removed `-llr`
flag, a `-Dkey value` pair Maven only accepts as `-Dkey=value`, and a `workdir` that does not exist.
Each one cost a full failed call plus its output replayed on every later request.

Every rule here is deterministic (no heuristics on success/failure output), states the corrected
command, and returns ``None`` when the command is fine. ``precheck_command`` is pure apart from
the local ``workdir`` stat.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Optional

# Variables whose value is a path LIST, so `;` is the Windows list separator inside them.
_PATH_LIST_VARS = frozenset({
    "PATH", "PYTHONPATH", "CLASSPATH", "NODE_PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "MANPATH",
})
# `VAR=value;rest` with no space after the `;`: the shell assigns VAR, then runs `rest` as the command
# — how `PYTHONPATH=src;.bench-tmp python ...` failed with `.bench-tmp: command not found`.
_GLUED_SEMICOLON_ASSIGNMENT_RX = re.compile(
    r"(?:^|[;&|]\s*)([A-Za-z_][A-Za-z0-9_]*)=([^;\s'\"]*);([^\s;|&'\"`]+)"
)
# A continuation that is itself a path segment (`.bench-tmp`, `C:/x`, `src/lib`), not a command name.
_PATH_SEGMENT_RX = re.compile(r"[./\\]")
# A next word that is unmistakably an executable path the user meant to RUN after the assignment
# (`PYTHONPATH=src;./run.sh`, `PATH=$PATH:/opt/bin;/usr/bin/python x`): never the glued-list bug.
_COMMAND_PATH_PREFIXES = ("/", "./", "../", "~/", ".\\", "..\\", "~\\")

# Flags Maven 3.9+ removed; the run fails before the build starts.
_MAVEN_REMOVED_FLAGS = {
    "-llr": "`-llr` (legacy local repository) was removed in Maven 3.9.1",
    "--legacy-local-repository": "`--legacy-local-repository` was removed in Maven 3.9.1",
}

# Tokens that consume the next word as their argument, so `-Dfoo bar` is a define + a stray goal.
_MAVEN_DEFINE_FLAG = "-D"
# Maven lifecycle phases and build goals: a bare word after `-Dkey` is only legitimate when it is one
# of these (that is `-DskipTests test`), or when it is itself a flag/goal (`-o`, `surefire:test`).
_MAVEN_PHASES = frozenset({
    "validate", "initialize", "generate-sources", "process-sources", "generate-resources",
    "process-resources", "compile", "process-classes", "generate-test-sources", "process-test-sources",
    "generate-test-resources", "process-test-resources", "test-compile", "process-test-classes", "test",
    "prepare-package", "package", "pre-integration-test", "integration-test", "post-integration-test",
    "verify", "install", "deploy", "site", "site-deploy", "clean", "resources", "testResources",
})


def _maven_problem(command: str) -> Optional[str]:
    from tools.maven_output import is_maven_command

    if not is_maven_command(command):
        return None
    tokens = command.split()
    for index, token in enumerate(tokens):
        bare = token.strip("'\"")
        for flag, why in _MAVEN_REMOVED_FLAGS.items():
            if bare == flag or bare.startswith(flag + "="):
                return (
                    f"{why}. Drop it and point Maven at the local repository with "
                    "`-Dmaven.repo.local=<path>` (forward slashes) plus `-o`."
                )
        if bare.startswith(_MAVEN_DEFINE_FLAG) and bare not in (_MAVEN_DEFINE_FLAG, _MAVEN_DEFINE_FLAG * 2):
            if "=" in bare or index + 1 >= len(tokens):
                continue
            nxt = tokens[index + 1].strip("'\"")
            is_goal = nxt in _MAVEN_PHASES or ":" in nxt
            if not nxt.startswith("-") and not is_goal:
                return (
                    f"Maven only accepts `-Dkey=value` as one token — `{bare} {nxt}` defines "
                    f"`{bare[2:]}` as empty and then fails on the unknown lifecycle phase `{nxt}`. "
                    f"Write `{bare}={nxt}`."
                )
    return None


def _workdir_problem(workdir: str, cwd: Optional[str]) -> Optional[str]:
    """Missing local ``workdir`` (MSYS-style `/c/...` paths, `~`, `$`/`%VAR%` refs are left to the shell)."""
    raw = str(workdir or "").strip()
    if not raw or "$" in raw or "%" in raw or raw.startswith("~"):
        return None
    if sys.platform == "win32" and raw.startswith("/") and not raw.startswith("//"):
        return None  # Git Bash / MSYS path: bash resolves it, os.path would not
    if not os.path.isabs(raw) and not cwd:
        return None  # relative to a session cwd we were not given — the shell knows it
    candidate = raw if os.path.isabs(raw) or not cwd else os.path.join(str(cwd), raw)
    try:
        if os.path.isdir(candidate):
            return None
        parent = os.path.dirname(candidate.rstrip("/\\")) or candidate
    except OSError:
        return None
    if os.path.exists(candidate):
        return (
            f"workdir is not a directory: {raw}. Pass a directory path (or omit workdir= to stay in "
            "the current one)."
        )
    suggestion = f" The nearest existing parent is {parent}." if os.path.isdir(parent) else ""
    return (
        f"workdir does not exist: {raw}.{suggestion} Pass an existing directory (or omit workdir= to "
        "stay in the current one) instead of retrying the same path."
    )


def _glued_path_list_problem(text: str) -> Optional[str]:
    """A path-list assignment glued to `;continuation`, which the shell reads as two commands."""
    for match in _GLUED_SEMICOLON_ASSIGNMENT_RX.finditer(text):
        name, value, next_word = match.group(1), match.group(2), match.group(3)
        if name.upper() not in _PATH_LIST_VARS or not _PATH_SEGMENT_RX.search(next_word):
            continue
        if next_word.startswith(_COMMAND_PATH_PREFIXES):
            continue  # a real command path after `;` (export ...; ./run.sh) is valid shell
        joined = f"{value}{os.pathsep}{next_word}"
        return (
            f"`{name}={value};{next_word}` cannot work: the shell treats `;` as a command separator, "
            f"so it assigns `{name}` and then tries to run `{next_word}` as a command. Quote the value "
            f"so the shell keeps it whole — `{name}='{joined}' <command>` — or export it on its own "
            f"line (`export {name}='{joined}'`)."
        )
    return None


def precheck_command(
    command: str, *, workdir: Optional[str] = None, cwd: Optional[str] = None, env_type: str = "local",
) -> Optional[str]:
    """Actionable error for a command that cannot succeed as written, else ``None``."""
    text = (command or "").strip()
    if text:
        problem = _glued_path_list_problem(text) or _maven_problem(text)
        if problem:
            return problem
    if workdir and env_type == "local":
        return _workdir_problem(workdir, cwd)
    return None


__all__ = ["precheck_command"]
