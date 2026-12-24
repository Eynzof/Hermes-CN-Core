"""Maven terminal output digest + test-scoping hint.

A Maven run prints 1.5-6 KB of ``[INFO]`` scaffolding around the 5-15 lines that matter, and every
one of those bytes is replayed on each later request of the session (hermes_defection.md H-2: the
Gson/Maven track averaged 227,838 tokens vs 160,854 for the control, cache-read +50.5%). Two
deterministic levers, both pure functions over the command + output text:

* :func:`digest_maven_output` keeps the verdict (``BUILD SUCCESS``/``FAILURE``), every
  ``Tests run:`` / ``[ERROR]`` / ``[FATAL]`` line, the reactor/project headers and the timing, and
  drops ``Scanning``/``Downloading`` progress plus Maven's full ``usage: mvn`` option dump. The
  untouched log is written through the same spillover store the bounded-output envelope uses, so
  nothing is lost: the digest names the archive path.
* :func:`maven_scope_hint` names the cheaper next command when a run built the whole reactor
  instead of one module/test class (``-Dtest=Class#method`` / ``-pl module``).
"""
from __future__ import annotations

import hashlib
import re
from typing import Callable, Optional

# ``mvn``, ``mvn.cmd``, ``mvnw`` (wrapper) at a command position — the first word of a shell segment
# (after ``;``, ``&&``, ``||``, ``|``, ``(`` or a leading ``VAR=value`` assignment), never an argument.
_MAVEN_PROGRAM_NAMES = frozenset({"mvn", "mvn.cmd", "mvn.bat", "mvnw", "mvnw.cmd", "mvnw.bat"})
_SEGMENT_SPLIT_RX = re.compile(r"(?:\|\||&&|[;|()\n])")

# Only logs that carry real scaffolding are worth compressing.
MIN_DIGEST_CHARS = 1_200
# Bounded keeps so one pathological log cannot rebuild itself through the digest.
MAX_ERROR_LINES = 40
MAX_WARNING_LINES = 8

_KEEP_RX = re.compile(
    r"^(?:\[ERROR\]|\[FATAL\]|\[INFO\] BUILD |\[INFO\] Building |\[INFO\] Total time|"
    r"\[INFO\] Finished at|\[INFO\] Reactor Summary|\[INFO\] Results|"
    r"\[INFO\] Tests run:|Tests run:|Tests in error|BUILD SUCCESS|BUILD FAILURE|"
    r"\[INFO\] Maven |Unsupported options:|usage: mvn)"
)
_WARNING_RX = re.compile(r"^\[WARNING\]")
_DROP_RX = re.compile(
    r"^(?:\[INFO\] Scanning|\[INFO\] Download|\[INFO\] Progress|\[INFO\] +$|\[INFO\]$)"
)
_USAGE_RX = re.compile(r"^(?:usage: mvn|Options:$)")


def is_maven_command(command: str) -> bool:
    """Whether the shell command invokes Maven (``mvn`` / ``mvn.cmd`` / ``mvnw``) as a command.

    Only a segment's command word counts, so ``echo mvn`` or ``cat pom.xml`` are not Maven runs.
    """
    if not command:
        return False
    for segment in _SEGMENT_SPLIT_RX.split(str(command)):
        words = segment.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words.pop(0)  # skip leading VAR=value assignments
        if not words:
            continue
        program = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        if program in _MAVEN_PROGRAM_NAMES:
            return True
    return False


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def _compact_usage_dump(lines: list[str]) -> tuple[list[str], int]:
    """Cut Maven's ``usage: mvn ... Options:`` help dump down to its first line.

    The removed block is the option table (`` -am,--also-make ...``), the reason a one-line
    "Option '-llr' is not supported" error arrived as 5 KB of text.
    """
    out: list[str] = []
    dropped = 0
    in_usage = False
    for line in lines:
        if _USAGE_RX.match(line):
            if not in_usage:
                out.append(line)
                in_usage = True
            else:
                dropped += 1
            continue
        if in_usage:
            dropped += 1
            continue
        out.append(line)
    return out, dropped


def _select_lines(lines: list[str]) -> tuple[list[str], int]:
    kept: list[str] = []
    errors = warnings = 0
    seen_verdict = False
    for line in lines:
        if _WARNING_RX.match(line):
            if warnings < MAX_WARNING_LINES:
                kept.append(line)
                warnings += 1
            continue
        if not _KEEP_RX.match(line):
            continue
        if line.startswith(("[ERROR]", "[FATAL]")):
            if errors >= MAX_ERROR_LINES:
                continue
            errors += 1
        if line.startswith(("[INFO] BUILD SUCCESS", "[INFO] BUILD FAILURE", "BUILD SUCCESS", "BUILD FAILURE")):
            if seen_verdict:
                continue
            seen_verdict = True
        kept.append(line)
    return kept, len(lines) - len(kept)


def digest_maven_output(
    command: str, output: str, *, spill: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """Compressed Maven log for *output*, or ``None`` when there is nothing to compress.

    ``spill`` receives the untouched log and returns a readable path (or ``None``); the digest
    names it so the model can page the full text instead of re-running the build.
    """
    if not output or not is_maven_command(command) or len(output) < MIN_DIGEST_CHARS:
        return None
    lines = output.splitlines()
    reduced, usage_dropped = _compact_usage_dump(lines)
    kept, dropped = _select_lines(reduced)
    dropped += usage_dropped
    if not kept or dropped < max(8, len(lines) // 4):
        return None
    digest_body = "\n".join(kept)
    if len(digest_body) >= len(output) - 400:  # the envelope would save nothing
        return None
    path = None
    if spill is not None:
        try:
            path = spill(output)
        except Exception:  # health: allow BLE001 -- a failed spill only drops the recovery pointer
            path = None
    summary = (
        f"[maven digest: {len(kept)} of {len(lines)} lines kept "
        f"({len(output) - len(digest_body):,} chars of [INFO] scaffolding dropped)]"
    )
    if path:
        summary += f"\nFull log: {path} — read_file/search_files it instead of re-running the build."
    return f"{summary}\n{digest_body}"


def _spill_via_store(text: str) -> Optional[str]:
    """Write the untouched log through the shared spillover store; ``None`` on any failure."""
    from tools.tool_result_storage import _write_to_spillover

    name = "mvn-" + hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:12] + ".log"
    return _write_to_spillover(text, name)


def digest_terminal_output(command: str, output: str) -> Optional[str]:
    """:func:`digest_maven_output` wired to the spillover store (the terminal-call entry point)."""
    return digest_maven_output(command, output, spill=_spill_via_store)


# Goals that build/test the reactor; a run with no scoping flag pays for every module.
_REACTOR_GOAL_RX = re.compile(r"(?:^|\s)(?:test|verify|install|package|deploy|compile|test-compile)(?:\s|$)")
_SCOPE_FLAG_RX = re.compile(r"(?:^|\s)(?:-Dtest=|-pl\b|-f\b|--projects\b|--file\b|-N\b|--non-recursive\b|-rf\b)")


def maven_scope_hint(command: str) -> Optional[str]:
    """Hint when a Maven run built the whole reactor instead of one module or test class."""
    if not is_maven_command(command):
        return None
    text = str(command)
    if not _REACTOR_GOAL_RX.search(text) or _SCOPE_FLAG_RX.search(text):
        return None
    return (
        "This ran the whole Maven reactor. Next time scope it: `-Dtest=ClassName#method` (one test "
        "class) or `-pl module` (one module), keeping the same -o/-B/-s/-Dmaven.repo.local flags that "
        "worked here."
    )


__all__ = [
    "MIN_DIGEST_CHARS",
    "digest_maven_output",
    "digest_terminal_output",
    "is_maven_command",
    "maven_scope_hint",
]
