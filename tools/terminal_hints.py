"""Output-pattern failure hints for the terminal tool.

Extends the exit-code semantics table in ``terminal_tool`` with a bounded scan of failed-command
output mapped to ONE short, actionable recovery hint. Rules: only fires on non-zero exit; first
match wins, patterns ordered by observed production frequency; scans only the first
``_SCAN_CHARS`` so hints key on error headers, not deep context; hints state the *next action*
in 1-2 sentences; pure function, no I/O or config reads.
"""
from __future__ import annotations


import re
import sys
from typing import Callable, Optional

_SCAN_CHARS = 4000

_MAVEN_CLASSWORLDS_RX = re.compile(
    r"org\.codehaus\.plexus\.classworlds\.launcher\.Launcher"
)
_MAVEN_CLASSWORLDS_FAILURE_RX = re.compile(
    r"ClassNotFoundException|Could not find or load main class|"
    r"找不到或无法加载主类|\ufffd"
)


def _maven_classworlds_hint(
    command: str, output: str, *, is_windows: bool | None = None
) -> Optional[str]:
    """Recovery hint for Maven's ``classworlds`` Launcher not being found.

    Under Git Bash on Windows ``MSYS_NO_PATHCONV=1`` makes the extensionless
    ``mvn`` POSIX script hand ``/c/...`` classpaths to native ``java.exe``,
    which can never load them. ``is_windows`` is injectable for unit tests;
    production reads ``sys.platform``.
    """
    if not _MAVEN_CLASSWORLDS_RX.search(output):
        return None
    if not _MAVEN_CLASSWORLDS_FAILURE_RX.search(output):
        return None
    windows = (sys.platform == "win32") if is_windows is None else is_windows
    if windows:
        return (
            "Maven's POSIX `mvn` script passed MSYS `/c/...` classpaths to native java.exe. "
            "Run `mvn.cmd` instead (e.g. `mvn.cmd test`, or the full "
            "`C:/path/to/maven/bin/mvn.cmd`); do NOT hand-craft `java -cp ... Launcher` — "
            "mvn.cmd uses native Windows paths and keeps MAVEN_ARGS/settings."
        )
    return (
        "Maven could not load its classworlds launcher. Check `which mvn` and that "
        "M2_HOME/MAVEN_HOME point at a complete Maven install; do not hand-craft "
        "`java -cp ... Launcher`."
    )


def _maven_hint(command: str, output: str) -> Optional[str]:
    return _maven_classworlds_hint(command, output)


_PYTEST_NOT_IMPORTABLE_RX = re.compile(r"No module named '?pytest'?(?![\w.])")
_JEST_NO_TESTS_RX = re.compile(r"No tests found, exiting with code 1")
_NODE_CANNOT_FIND_MODULE_RX = re.compile(r"Cannot find module '([^']+)'")


def _pytest_not_importable_hint(command: str, output: str) -> Optional[str]:
    """A src-layout project that ships pytest itself cannot ``python -m pytest`` until its own source
    is on PYTHONPATH (hermes_defection.md 2026-12-24 defects 3/6: T09 lost 2 requests / 21,306 tokens
    to one missing PYTHONPATH=src)."""
    if not _PYTEST_NOT_IMPORTABLE_RX.search(output):
        return None
    return (
        "pytest is not importable from this interpreter. If this project IS pytest (a src-layout "
        "tree), it is not a missing dependency: run it from the repo root with the project's own "
        "src first on PYTHONPATH — `PYTHONPATH=src <python> -m pytest ...` (Windows: "
        "`PYTHONPATH=C:/repo/src;C:/other/src`), or the interpreter that already has pytest "
        "installed. `pip install pytest` is not the fix."
    )


def _jest_no_tests_hint(command: str, output: str) -> Optional[str]:
    """jest ran but selected no file: its testMatch / roots / ignore patterns skipped the new test
    (hermes_defection.md 2026-12-24 defect 6: T26's .bench-tmp/verify.test.js)."""
    if not _JEST_NO_TESTS_RX.search(output):
        return None
    return (
        "jest ran but its testMatch/roots/ignore patterns selected no file (a test written outside "
        "__tests__ or under an ignored directory is skipped). Target it explicitly with "
        "`--testRegex` / `--testPathIgnorePatterns` (e.g. `npx jest --testRegex "
        "'verify[.]test[.]js$'`), or move the file where jest looks: __tests__/<name>.test.js."
    )


def _node_cannot_find_module_hint(command: str, output: str) -> Optional[str]:
    m = _NODE_CANNOT_FIND_MODULE_RX.search(output)
    if not m:
        return None
    return (
        f"Node could not resolve '{m.group(1)}'. A relative specifier needs ./ (or ../), a workspace "
        "package needs its package name, and under jest a CommonJS `require` of an ESM-only module "
        "(or the reverse) fails exactly this way — map it in moduleNameMapper, pass "
        "`--experimental-vm-modules`, or run the file with node directly instead of retrying."
    )


def _regex_hint(pattern: str, message: str | Callable[[str], str], flags: int = 0) -> Callable[[str, str], Optional[str]]:
    """Hint firing when ``pattern`` matches; ``{0}`` = first group, or ``message(group1)``."""
    rx = re.compile(pattern, flags)

    def hint(command: str, output: str) -> Optional[str]:
        m = rx.search(output)
        if m:
            return message(m.group(1)) if callable(message) else message.format(*m.groups())
        return None

    return hint


# Most `command not found` hits are bare `python` on python3-only distros.
_MISSING_COMMAND_HINTS = {
    "python": "This system has no bare `python` — use `python3`, or the project venv's "
              "interpreter (e.g. .venv/bin/python).",
    "pip": "This system has no bare `pip` — use `pip3`, `python3 -m pip`, or the project venv's "
           "pip (e.g. .venv/bin/pip).",
}


def _missing_command_hint(missing: str) -> str:
    return _MISSING_COMMAND_HINTS.get(missing) or (
        f"`{missing}` is not installed or not on PATH. Verify with `which {missing}`; install it "
        "or use an absolute path instead of retrying the same command.")


# Ordered by production frequency — first match wins.
_OUTPUT_HINTS: list[Callable[[str, str], Optional[str]]] = [
    # gh version drift; gh already prints the valid field list.
    _regex_hint(r'Unknown JSON field: "?(\w+)',
                "The installed gh does not support the JSON field '{0}'. The valid field list is "
                "printed in the output above — retry using only fields from that list."),
    _regex_hint(r"^CONFLICT |Automatic merge failed|needs merge",
                "Git merge conflict. Do not retry this command. Resolve the conflicted files "
                "listed above (edit, then `git add`), then continue (`git rebase --continue` / "
                "commit the merge) — or abort with `--abort`.", re.MULTILINE),
    # Maven launch failures: hit on the first stderr lines well inside the scan window.
    _maven_hint,
    _regex_hint(r"maven\.multiModuleProjectDirectory\s+system property is not set",
                "A raw `java -cp ... Launcher` start is missing Maven's launcher properties. "
                "Do not hand-craft java -cp commands — run `mvn.cmd` (Windows) / `mvn` (POSIX) "
                "so the script sets maven.multiModuleProjectDirectory and applies MAVEN_ARGS."),
    _regex_hint(r"Option '-llr' is not supported starting with Maven",
                "`-llr` was removed in Maven 3.9.1 — drop it. Point at the local repo with "
                "`-Dmaven.repo.local=C:/path/to/m2` (forward slashes) and use `-o` only when "
                "that repo is already populated."),
    _regex_hint(r"(?:bash: line \d+: |bash: |sh: \d*:? ?)?([\w.+-]+): command not found",
                _missing_command_hint),
    # Test-runner load failures are a one-line fix, not a dependency hunt
    # (hermes_defection.md 2026-12-24 defects 3/6: T09's missing PYTHONPATH=src, T26's jest load).
    _pytest_not_importable_hint,
    _jest_no_tests_hint,
    _node_cannot_find_module_hint,
    # Almost always a venv-activation slip, not a missing dependency.
    _regex_hint(r"(?:ModuleNotFoundError|ImportError): No module named '?([\w.]+)",
                "Python cannot import '{0}'. Most often the wrong interpreter is running: "
                "activate the project venv (e.g. `source .venv/bin/activate`) or invoke its python "
                "directly. Only pip install if the package is genuinely absent from that venv."),
    _regex_hint(r"(?:fatal|error):.*?'([^']+)' already exists",
                "'{0}' already exists — retrying unchanged will keep failing. Reuse it, choose "
                "another name, or delete it first if it is genuinely stale."),
    _regex_hint(r"API rate limit|was submitted too quickly",
                "GitHub API rate limit hit — immediate retries will keep failing. Continue with "
                "other work and retry this operation later."),
    _regex_hint(r"Permission denied|EACCES",
                "Permission denied. Check ownership/mode of the target path (`ls -la`); prefer a "
                "user-writable location. Only escalate to sudo if the task genuinely requires it."),
]

# Exit-code-only hints for codes the terminal_tool semantics table does not
# cover per-command. Checked after output patterns.
_EXIT_CODE_HINTS: dict[int, str] = {
    126: "Exit 126: the file was found but is not executable — `chmod +x` it or invoke it via its interpreter (e.g. `bash script.sh`).",
    137: "Exit 137: the process was SIGKILLed — usually out-of-memory or an external kill. Reduce memory use or check `dmesg | tail` before retrying.",
    124: "Exit 124: the command hit its timeout. Raise timeout= (foreground max 600s) or run it with background=true and notify_on_complete=true.",
}


# Masked-success detection: `cargo build 2>&1 | tail -20` exits with tail's 0
# (no pipefail) and `cargo build || echo FAILED` with echo's 0, so the model can
# conclude a build passed while the output says it failed. Conservative: BOTH a
# masking command shape AND a strong tool-specific failure shape must hold, and
# read-only heads (`grep ... | head`) are excluded because their output
# legitimately contains error text. Advisory only — exit_code is never changed.

# Consumers whose exit status says nothing about the upstream command.
_PASSTHROUGH_CONSUMERS = r"(?:tail|head|cat|tee|less|more|wc|sort|uniq)"

# Command shapes that swallow an upstream status -> warning, checked in order.
_MASKING_SHAPES: list[tuple[re.Pattern[str], str]] = [
    # Top-level `... | tail -20` (not `||`); consumer must be the LAST segment.
    (re.compile(r"(?<!\|)\|(?!\|)\s*" + _PASSTHROUGH_CONSUMERS + r"\b[^|]*$"),
     "exit_code 0 here is the status of the last pipeline command (tail/head/cat/...), NOT of "
     "the command before the pipe — and the output contains failure indicators. Treat this run "
     "as FAILED until proven otherwise: re-run the command WITHOUT the pipe (output is "
     "auto-truncated and the full text is saved to a file, so piping through tail/head is never "
     "needed) to get the real exit code."),
    # `cmd || echo ...` / `cmd || true` — fallback swallows the failure status.
    (re.compile(r"\|\|\s*(?:echo\b|printf\b|true\b|:\s|:$)"),
     "exit_code 0 here is the status of the `||` fallback (echo/true), NOT of the command before "
     "it — and the output contains failure indicators. Treat this run as FAILED until proven "
     "otherwise: re-run the command bare to get its real exit code."),
]

_READONLY_HEADS = frozenset({
    "grep", "rg", "ag", "find", "ls", "cat", "head", "tail", "jq", "awk",
    "sed", "strings", "zcat", "journalctl", "dmesg", "echo", "printf"})

# Strong failure shapes keyed to specific tools so that error-mentioning
# *content* (diffs, logs, commit messages) rarely matches.
_FAILURE_SHAPES = re.compile(
    r"(?:"
    r"error\[E\d+\]"                          # rustc
    r"|error: could not compile"              # cargo
    r"|error: aborting due to"                # rustc summary
    r"|Traceback \(most recent call last\)"   # python
    r"|(?m:^(?:=+ )?\d+ failed)"              # pytest summary
    r"|(?m:^FAILED (?:\S+::|\S+\.py))"        # pytest per-test lines
    r"|compilation terminated\."              # gcc/clang
    r"|npm ERR!"                              # npm
    r"|BUILD FAILED|Build FAILED"             # gradle/msbuild/echoed fallbacks
    r"|FAILED: "                              # ninja
    r"|(?m:^make(?:\[\d+\])?: \*\*\*)"        # make
    r")")


def _first_token(command: str) -> str:
    """Basename of the command head, skipping leading env-var assignments."""
    for tok in (command or "").strip().split():
        if "=" not in tok or tok.startswith(("=", "./", "/")):
            return tok.rsplit("/", 1)[-1]
    return ""


def annotate_masked_success(command: str, output: str) -> Optional[str]:
    """Warning note when an exit-0 result likely masks a failure (caller gates on exit 0)."""
    cmd = command or ""
    window = (output or "")[:_SCAN_CHARS]
    if (not cmd or not window or _first_token(cmd) in _READONLY_HEADS
            or not _FAILURE_SHAPES.search(window)):
        return None
    return next((note for rx, note in _MASKING_SHAPES if rx.search(cmd)), None)


def annotate_failure(command: str, exit_code: int, output: str) -> Optional[str]:
    """Return one short recovery hint for a failed command, or None (exit 0)."""
    if exit_code == 0:
        return None
    window = (output or "")[:_SCAN_CHARS]
    for fn in _OUTPUT_HINTS if window else ():
        try:
            if hint := fn(command or "", window):
                return hint
        except Exception:
            continue
    return _EXIT_CODE_HINTS.get(exit_code)
