"""Convergence gate: a verification that passes after an edit signals the run can wrap up.

An edit followed by a verification-shaped terminal command (``pytest``, ``jest``, ``mvn``,
``gradle``, ``npm test``, ``node --test``, ``go test``, ``cargo test``, ``unittest``,
``bin/test``, ``dotnet test``, ``ctest``) exiting 0 appends a cache-safe ``[converged]``
notice to that tool result. Further tool calls — including terminal probes such as
``python -c`` / ``node -e`` — spend a ``max_calls`` budget with a reminder on each result,
while a verification command that FAILS reopens the run.

``hard_gate`` is opt-in and **off by default** so finishing the task always comes first.
When enabled and past ``max_calls``, further ``read_file`` / ``search_files`` calls are
answered with a guardrail refusal until a new edit reopens the run. Terminal commands are
never replaced by a refusal (their output/side effects already happened); edits and
verification commands are never refused.

Convergence state resets at the start of every new user turn (``turn_context._reset_per_turn_agent_state``)
so a subsequent read-only question is never polluted by a previous turn's ``[converged]`` state.

Config (``convergence_gate`` in config.yaml): ``enabled``, ``max_calls``, ``hard_gate`` (default false).
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger("hermes.convergence_gate")

EDIT_TOOL_NAMES = frozenset({"patch", "write_file"})
EXPLORATION_TOOL_NAMES = frozenset({"read_file", "search_files"})
DEFAULT_MAX_CALLS = 2

_ENV_ASSIGN_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_PREFIXES = frozenset({"env", "time", "command", "exec", "sudo", "nice", "nohup"})
_TEST_PROGRAMS = frozenset({
    "pytest", "py.test", "unittest", "nox", "tox", "jest", "vitest", "mocha", "ava", "ctest",
})
_MAVEN_PROGRAMS = frozenset({"mvn", "mvn.cmd", "mvn.bat", "mvnw", "mvnw.cmd", "mvnw.bat"})
_GRADLE_PROGRAMS = frozenset({"gradle", "gradlew", "gradlew.bat"})
_PACKAGE_RUNNERS = frozenset({"npm", "yarn", "pnpm"})
_NPX_PROGRAMS = frozenset({"npx", "bunx", "pnpx"})
_NODE_TEST_SCRIPTS = frozenset({
    "jest", "jest.js", "mocha", "mocha.js", "ava", "vitest", "vitest.mjs", "vitest.js",
})
_TEST_MODULES = frozenset({"pytest", "py.test", "unittest", "nox", "tox"})
_PY_FLAGS_WITH_VALUE = frozenset({"-X", "-W", "-Q"})
_NODE_FLAGS_WITH_VALUE = frozenset({
    "-r", "--require", "--loader", "--import", "--input-type", "--experimental-loader", "--conditions",
})
_PACKAGE_FLAGS_WITH_VALUE = frozenset({
    "--workspace", "-w", "--prefix", "-C", "--cwd", "--filter", "--dir", "--registry",
})
_MVN_FLAGS_WITH_VALUE = frozenset({"-f", "--file", "-pl", "--projects", "-P", "-s", "-gs", "-T", "-l"})
_GRADLE_FLAGS_WITH_VALUE = frozenset({"-p", "--project-dir", "-b", "--build-file", "-I", "--init-script", "-x"})

# Universal help/version flags that exit without running tests on any runner.
_UNIVERSAL_INFO_FLAGS = frozenset({
    "-h", "--help", "--version", "-version", "--help-all", "--usage",
})
# Pytest-specific discovery/info flags (keep -v allowed: pytest -v runs tests verbosely).
_PYTEST_INFO_FLAGS = frozenset({
    "-V", "--collect-only", "--co", "--fixtures", "--markers", "--setup-only", "--setup-plan",
})
# JS test runners where -v / -V print version rather than running verbose tests.
_JS_TEST_PROGRAMS = frozenset({"jest", "vitest", "mocha", "ava"})
_JS_INFO_FLAGS = frozenset({"-v", "-V", "--listTests", "--showConfig"})
# Maven/Gradle flags that print version instead of running a build/test goal.
_JVM_INFO_FLAGS = frozenset({"-v", "-V"})


def _program_name(word: str) -> str:
    """Bare lower-cased program name of one path-ish token (``./gradlew.bat`` -> ``gradlew.bat``)."""
    text = str(word or "").strip().strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return text.removesuffix(".exe")


def _is_python(program: str) -> bool:
    return program in ("python", "py") or bool(re.fullmatch(r"python\d+(?:\.\d+)?", program))


def _has_any_flag(args: list[str], flags: frozenset[str]) -> bool:
    return any(word in flags for word in args)


def _positionals(
    args: list[str], value_flags: frozenset[str] = frozenset(), skip_plus: bool = False,
) -> list[str]:
    """Non-flag words, dropping the value of flags that take one."""
    out: list[str] = []
    index = 0
    while index < len(args):
        word = args[index]
        if word in value_flags:
            index += 2
            continue
        if word.startswith("-") or (skip_plus and word.startswith("+")):
            index += 1
            continue
        out.append(word)
        index += 1
    return out


def _python_runs_tests(args: list[str]) -> bool:
    """``python -m pytest|unittest``, ``python bin/test``, ``python setup.py test`` — not ``python -c``."""
    if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS):
        return False
    index = 0
    while index < len(args):
        word = args[index]
        if word in ("-c", "-V"):
            return False
        if word == "-m":
            module = args[index + 1] if index + 1 < len(args) else ""
            base_mod = module.split(".", 1)[0]
            if base_mod not in _TEST_MODULES:
                return False
            rest = args[index + 2:]
            if base_mod in ("pytest", "py.test") and _has_any_flag(rest, _PYTEST_INFO_FLAGS):
                return False
            return True
        if word in _PY_FLAGS_WITH_VALUE:
            index += 2
            continue
        if word.startswith("-"):
            index += 1
            continue
        path = word.replace("\\", "/").lower()
        base = _program_name(path)
        if base == "setup.py":
            rest = _positionals(args[index + 1:], _PY_FLAGS_WITH_VALUE)
            return bool(rest) and rest[0].lower() == "test"
        return path.endswith("bin/test") or base in _NODE_TEST_SCRIPTS
    return False


def _node_runs_tests(args: list[str]) -> bool:
    """``node --test`` / ``node <path>/jest.js`` — not ``node -e <probe>``."""
    if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS):
        return False
    index = 0
    while index < len(args):
        word = args[index]
        if word == "--test":
            return True
        if word in ("-e", "--eval", "-p", "--print", "-v"):
            return False
        if word in _NODE_FLAGS_WITH_VALUE:
            index += 2
            continue
        if word.startswith("-"):
            index += 1
            continue
        if _program_name(word) in _NODE_TEST_SCRIPTS:
            return not _has_any_flag(args[index + 1:], _JS_INFO_FLAGS)
        return False
    return False


def _package_runner_runs_test(args: list[str]) -> bool:
    if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS):
        return False
    words = _positionals(args, _PACKAGE_FLAGS_WITH_VALUE)
    if not words:
        return False
    if words[0] == "test":
        return True
    if words[0] in ("run", "run-script"):
        script = words[1] if len(words) > 1 else ""
        return script == "test" or script.startswith("test:") or script.startswith("test-")
    return False


def _jvm_build_runs_tests(program: str, args: list[str]) -> bool:
    """Maven / Gradle invocation with at least one real goal/task (never ``mvn -v`` / ``gradlew --version``)."""
    if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS) or _has_any_flag(args, _JVM_INFO_FLAGS):
        return False
    vflags = _MAVEN_PROGRAMS
    value_flags = _MVN_FLAGS_WITH_VALUE if program in vflags else _GRADLE_FLAGS_WITH_VALUE
    goals = _positionals(args, value_flags)
    if not goals:
        return False
    return not all(g.lower().startswith("help:") or g.lower() == "help" for g in goals)


def _strip_shell_prefixes(words: list[str]) -> list[str]:
    remaining = list(words)
    while remaining:
        head = remaining[0]
        if _ENV_ASSIGN_RX.match(head):
            remaining.pop(0)
            continue
        if _program_name(head) in _SHELL_PREFIXES:
            remaining.pop(0)
            while remaining and (remaining[0].startswith("-") or _ENV_ASSIGN_RX.match(remaining[0])):
                remaining.pop(0)
            continue
        break
    return remaining


def _test_program_is_verification(program: str, args: list[str]) -> bool:
    if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS):
        return False
    if program in ("pytest", "py.test") and _has_any_flag(args, _PYTEST_INFO_FLAGS):
        return False
    if program in _JS_TEST_PROGRAMS and _has_any_flag(args, _JS_INFO_FLAGS):
        return False
    return True


def _subcommand_is_verification(program: str, args: list[str]) -> bool:
    if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS):
        return False
    if program in ("go", "dotnet"):
        stripped = _positionals(args, frozenset({"-C"}))
        return bool(stripped) and stripped[0] == "test"
    if program == "cargo":
        if _has_any_flag(args, frozenset({"-V"})):
            return False
        stripped = _positionals(args, frozenset({"--manifest-path", "-Z"}), skip_plus=True)
        return bool(stripped) and stripped[0] == "test"
    if program == "make":
        stripped = _positionals(args, frozenset({"-C", "-f", "-I", "-j"}))
        return bool(stripped) and (stripped[0] in ("test", "check") or stripped[0].startswith("test"))
    if program == "setup.py":
        stripped = _positionals(args)
        return bool(stripped) and stripped[0].lower() == "test"
    return False


def _segment_tokens(segment: str) -> list[str]:
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        tokens = [part.strip("'\"") for part in str(segment or "").split()]
    return [t for t in tokens if t]


def _segment_is_verification(segment: str) -> bool:
    words = _strip_shell_prefixes(_segment_tokens(segment))
    if not words:
        return False
    raw_program, args = words[0], words[1:]
    program = _program_name(raw_program)
    if program in _TEST_PROGRAMS:
        return _test_program_is_verification(program, args)
    if program in _MAVEN_PROGRAMS or program in _GRADLE_PROGRAMS:
        return _jvm_build_runs_tests(program, args)
    if raw_program.replace("\\", "/").lower().endswith("bin/test"):
        return not _has_any_flag(args, _UNIVERSAL_INFO_FLAGS)
    if program in _NPX_PROGRAMS:
        if _has_any_flag(args, _UNIVERSAL_INFO_FLAGS):
            return False
        stripped = _positionals(args)
        return bool(stripped) and _segment_is_verification(" ".join(stripped))
    if program in _PACKAGE_RUNNERS:
        return _package_runner_runs_test(args)
    if program in ("go", "dotnet", "cargo", "make", "setup.py"):
        return _subcommand_is_verification(program, args)
    if _is_python(program):
        return _python_runs_tests(args)
    if program == "node":
        return _node_runs_tests(args)
    return False


def _split_shell_segments_with_ops(command: str) -> list[tuple[str, Optional[str]]]:
    """Split a shell command into ``(segment, following_operator)`` pairs respecting quotes."""
    segments: list[tuple[str, Optional[str]]] = []
    start = 0
    quote: Optional[str] = None
    escaped = False
    index = 0
    length = len(command)
    while index < length:
        ch = command[index]
        if escaped or (ch == "\\" and quote != "'"):
            escaped = not escaped
            index += 1
            continue
        if quote or ch in "'\"":
            quote = None if ch == quote else (quote or ch)
            index += 1
            continue
        op = _operator_at(command, index)
        if op is None:
            index += 1
            continue
        raw = command[start:index].strip()
        if raw:
            segments.append((raw, op))
        index += 1 if ch == "\n" else len(op)
        start = index
    trailing = command[start:].strip()
    if trailing:
        segments.append((trailing, None))
    return segments


def _operator_at(command: str, index: int) -> Optional[str]:
    ch = command[index]
    if command.startswith(("&&", "||", "|&"), index):
        return command[index:index + 2]
    if ch == "\n":
        return ";"
    if ch in ";|":
        return ch
    if ch == "&" and (index == 0 or command[index - 1] not in "<>") and not command.startswith(("&>", "&>>"), index):
        return "&"
    return None


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _int_at_least(value: Any, default: int, minimum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= minimum else default


@dataclass(frozen=True)
class ConvergenceBudget:
    """Resolved knobs for one session (clamped; a typo falls back to the default)."""

    enabled: bool = True
    max_calls: int = DEFAULT_MAX_CALLS
    # Opt-in refusal; off by default so a running session is never blocked mid-task.
    hard_gate: bool = False

    @classmethod
    def from_mapping(cls, data: Any) -> ConvergenceBudget:
        if not isinstance(data, Mapping):
            return cls()
        defaults = cls()
        return cls(
            enabled=_as_bool(data.get("enabled"), defaults.enabled),
            max_calls=_int_at_least(data.get("max_calls"), defaults.max_calls, 0),
            hard_gate=_as_bool(data.get("hard_gate"), defaults.hard_gate),
        )

    @classmethod
    def from_config(cls, config: Any = None) -> ConvergenceBudget:
        if config is None:
            try:
                from hermes_cli.config import load_config_readonly
                config = load_config_readonly()
            except Exception:  # health: allow BLE001 -- an unreadable config keeps the defaults
                config = {}
        section = config.get("convergence_gate") if isinstance(config, Mapping) else None
        return cls.from_mapping(section)


def is_verification_command(command: Any) -> bool:
    """True when *command* runs a test suite whose exit status is not masked by the shell.

    Matches the command word of unmasked segments in the final ``;``-separated sequence:
    * ``cd app && pytest -q`` and ``pytest -q && echo ok`` count (``&&`` preserves non-zero failure);
    * ``pytest || true``, ``npm test || :``, ``pytest ; true`` and ``pytest | cat`` do NOT count
      because the shell hides a failing test exit code;
    * help/version/discovery invocations (``mvn -v``, ``pytest --version``, ``pytest -h``) do NOT count.
    """
    text = str(command or "")
    if not text.strip():
        return False
    segments = _split_shell_segments_with_ops(text)
    if not segments or any(op == "&" for _, op in segments):
        return False
    # Only the final `;`-separated sequence determines the command's exit status.
    seq_start = max((i + 1 for i, (_, op) in enumerate(segments[:-1]) if op == ";"), default=0)
    final_seq = segments[seq_start:]
    ops = {op for _, op in final_seq[:-1]}
    # Any fallback (`||`) or pipeline (`|`, `|&`) masks a failing verification exit code.
    if ops & {"||", "|", "|&"}:
        return False
    return any(_segment_is_verification(seg) for seg, _ in final_seq)


def _result_payload(result: Any) -> dict:
    """The tool result as a dict, or ``{}`` (results are JSON strings from the tool layer)."""
    if not isinstance(result, str) or not result.lstrip().startswith("{"):
        return {}
    try:
        payload = json.loads(result)
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class ConvergenceObservation:
    """What the executor should do with one tool call's outcome."""

    notice: str = ""
    blocked: bool = False
    calls_since_convergence: int = 0

    def blocked_result(self) -> str:
        return json.dumps({
            "success": False,
            "error": (
                f"Tool paused: the verification that ran after your last edit already passed, and "
                f"{self.calls_since_convergence} further tool calls followed. The task is done — "
                f"answer now with what changed and what is verified. Edit again only if a requirement "
                f"is still unmet."
            ),
            "convergence_gate": {"calls_since_convergence": self.calls_since_convergence},
            "hint": (
                "patch/write_file and a verification command still run; read_file/search_files are "
                "paused until a new edit or a verification command reopens the run. Terminal commands "
                "always run."
            ),
            "guardrail_refusal": True,
        }, ensure_ascii=False)


_GATE_ON_TAIL = (
    "After {max_calls} more tool call(s), read/search and terminal probes pause; patch/write_file "
    "and verification commands keep working."
)
_GATE_OFF_TAIL = "patch/write_file and verification commands keep working."
_CONVERGED_NOTICE = (
    "[converged] {command} passed after your edit. If the requested change is complete, answer now "
    "— stop probing. {tail}"
)
_STILL_CALLING_NOTICE = (
    "[converged] {count} tool call(s) since the verification passed. If the requested change is "
    "complete, answer now; otherwise make the edit the remaining requirement needs."
)
_OVER_BUDGET_NOTICE_ON = (
    "[converged] {count} tool call(s) since the verification passed — over the {max_calls} allowed. "
    "Answer now with what changed and what is verified: read/search and terminal probes are paused, "
    "only patch/write_file and a verification command still run."
)
_OVER_BUDGET_NOTICE_OFF = (
    "[converged] {count} tool call(s) since the verification passed with no new edit. If the "
    "requested change is complete, answer now with what changed and what is verified; otherwise "
    "make the edit the remaining requirement needs."
)


def is_probe_call(tool_name: str, args: Optional[Mapping[str, Any]]) -> bool:
    """Whether a post-convergence call probes instead of finishing the job."""
    if tool_name in EXPLORATION_TOOL_NAMES:
        return True
    if tool_name == "terminal":
        return not is_verification_command((args or {}).get("command"))
    return False


class ConvergenceTracker:
    """Per-session convergence state (reset per user turn); lock-protected for concurrent tool batches."""

    def __init__(self, budget: Optional[ConvergenceBudget] = None) -> None:
        self.budget = budget or ConvergenceBudget()
        self._lock = threading.Lock()
        self.edited = False
        self.converged = False
        self.verifications_passed = 0
        self.calls_since_convergence = 0
        self._notice_sent = False

    def reset(self) -> None:
        with self._lock:
            self.edited = False
            self.converged = False
            self.calls_since_convergence = 0
            self._notice_sent = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "edited": self.edited,
                "converged": self.converged,
                "verifications_passed": self.verifications_passed,
                "calls_since_convergence": self.calls_since_convergence,
            }

    def observe(self, tool_name: str, args: Optional[Mapping[str, Any]], result: Any) -> ConvergenceObservation:
        """Account for one finished tool call; returns the notice / refusal to surface."""
        budget = self.budget
        if not budget.enabled:
            return ConvergenceObservation()
        args = args if isinstance(args, Mapping) else {}
        payload = _result_payload(result)
        with self._lock:
            if tool_name in EDIT_TOOL_NAMES:
                return self._observe_edit_locked(payload)
            if self.converged:
                return self._observe_converged_locked(budget, tool_name, args, payload)
            return self._observe_unconverged_locked(budget, tool_name, args, payload)

    def _observe_edit_locked(self, payload: dict) -> ConvergenceObservation:
        # Only a landed edit reopens the run; failed or non-JSON results change nothing.
        if payload and payload.get("success") is not False and not payload.get("error"):
            self.edited = True
            self.converged = False
            self.calls_since_convergence = 0
            self._notice_sent = False
        return ConvergenceObservation()

    def _observe_converged_locked(
        self, budget: ConvergenceBudget, tool_name: str, args: Mapping[str, Any], payload: dict,
    ) -> ConvergenceObservation:
        if tool_name == "terminal" and is_verification_command(args.get("command")):
            if payload.get("exit_code") != 0:
                self.converged = False
                self.calls_since_convergence = 0
                return ConvergenceObservation()
            return ConvergenceObservation(calls_since_convergence=self.calls_since_convergence)
        count = self.calls_since_convergence + 1
        # Only pure exploration reads may be refused; terminal calls already executed on host.
        if budget.hard_gate and count > budget.max_calls and tool_name in EXPLORATION_TOOL_NAMES:
            return ConvergenceObservation(blocked=True, calls_since_convergence=self.calls_since_convergence)
        self.calls_since_convergence = count
        if count > budget.max_calls:
            template = _OVER_BUDGET_NOTICE_ON if budget.hard_gate else _OVER_BUDGET_NOTICE_OFF
        else:
            template = _STILL_CALLING_NOTICE
        notice = template.format(count=count, max_calls=budget.max_calls)
        return ConvergenceObservation(notice="\n\n" + notice, calls_since_convergence=count)

    def _observe_unconverged_locked(
        self, budget: ConvergenceBudget, tool_name: str, args: Mapping[str, Any], payload: dict,
    ) -> ConvergenceObservation:
        if (tool_name == "terminal" and self.edited
                and payload.get("exit_code") == 0 and is_verification_command(args.get("command"))):
            self.converged = True
            self.verifications_passed += 1
            self.calls_since_convergence = 0
            command = str(args.get("command") or "").strip().splitlines()[0][:80]
            tail = _GATE_ON_TAIL.format(max_calls=budget.max_calls) if budget.hard_gate else _GATE_OFF_TAIL
            return ConvergenceObservation(
                notice="\n\n" + _CONVERGED_NOTICE.format(command=command, tail=tail))
        return ConvergenceObservation()


def tracker_for(agent: Any) -> Optional[ConvergenceTracker]:
    """The agent's tracker, or ``None`` for hand-built agent stubs without one."""
    tracker = getattr(agent, "_convergence_tracker", None)
    return tracker if isinstance(tracker, ConvergenceTracker) else None


def build_tracker(config: Any = None) -> ConvergenceTracker:
    """The session tracker for *config* (the whole config dict; ``None`` reads config.yaml)."""
    return ConvergenceTracker(ConvergenceBudget.from_config(config))


def convergence_gate(agent: Any, tool_name: str, args: Any, result: Any) -> Any:
    """Apply the session's convergence gate to one finished tool call.

    Non-string results (multimodal) and hand-built agent stubs without a tracker pass through
    untouched; an existing guardrail refusal is never re-judged.
    """
    from tools.results import is_guardrail_refusal

    tracker = tracker_for(agent)
    if tracker is None or not isinstance(result, str) or is_guardrail_refusal(result):
        return result
    try:
        outcome = tracker.observe(tool_name, args if isinstance(args, dict) else None, result)
    except Exception as exc:  # health: allow BLE001 -- bookkeeping must never break a tool result
        logger.debug("convergence gate observation failed for %s: %s", tool_name, exc)
        return result
    if outcome.blocked:
        return outcome.blocked_result()
    return result + outcome.notice if outcome.notice else result


__all__ = [
    "EDIT_TOOL_NAMES",
    "EXPLORATION_TOOL_NAMES",
    "ConvergenceBudget",
    "ConvergenceObservation",
    "ConvergenceTracker",
    "build_tracker",
    "convergence_gate",
    "is_probe_call",
    "is_verification_command",
    "tracker_for",
]
