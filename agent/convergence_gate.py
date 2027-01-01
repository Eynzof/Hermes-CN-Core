"""Convergence gate: a verification that passes after an edit ends the run.

hermes_defection.md H-2 (P0/P1): the T30 tail made 28 LLM requests and 39 tool calls with no
convergence signal at all — an edit landed, the run's own test suite went green, and the agent kept
probing (18 `node -e` self-tests) while every request replayed 30-65K of context. The report asked
for an "edit verified → stop" criterion; the control client's gate had a regression on the other
side (a zero-edit hard stop, kimix_defection.md K-1), so the rule here is deliberately narrow:

* an EDIT must have landed since the last verification this gate saw (`patch` / `write_file` with a
  success payload), and
* a verification-shaped terminal command (`pytest`, `jest`, `mvn`, `gradle`, `npm test`, `node
  --test`, `go test`, `cargo test`, `unittest`, `bin/test`, `dotnet test`, `ctest`) must exit 0.

  Opt-in via ``enabled: true`` (off by default so a self-written passing test never pressures the
  model into premature convergence). When enabled, the result carries a ``[converged]`` notice
  inside its JSON under ``_convergence_notice`` (never raw text after ``}``; prompt-cache prefix holds)
  and further tool calls spend a ``max_calls`` budget with a reminder on each result; a verification
  command that FAILS reopens the run (the edit is not verified after all). Terminal probes spend
  the same budget as a read.

``hard_gate`` is an OPT-IN refusal: when true and past ``max_calls``, further ``read_file`` /
``search_files`` calls are answered with a guardrail refusal (``guardrail_refusal``, so the failure
counters stay clean) until a new edit reopens the run. It is **off by default**: a session must
never be stopped or blocked mid-task to save tokens — finishing the task comes first. Terminal
calls are never replaced by a refusal even under ``hard_gate``: the command has already run by the
time the seam sees its result, so hiding that output would lose real work; a terminal probe past
the budget only carries the escalated notice. Edits and verification commands are never refused.

Round 2 (hermes_defection.md 2026-12-24, defect 1): the gate only paused read_file/search_files, so
a converged model answered the pause with ``python -c`` / ``node -e`` probes — 23 probe requests
across 8 runs burned 348,821 tokens (16.1% of the run's total). A terminal probe now spends the same
budget as a read, and a verification command that FAILS reopens the run.

  Config (``convergence_gate`` in config.yaml): ``enabled`` (default false), ``max_calls``,
  ``hard_gate`` (default false).
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger("hermes.convergence_gate")

EDIT_TOOL_NAMES = frozenset({"patch", "write_file"})
EXPLORATION_TOOL_NAMES = frozenset({"read_file", "search_files"})
DEFAULT_MAX_CALLS = 2

# A command that verifies an edit: a test runner or a build-and-test goal. `node -e <probe>` is
# deliberately NOT one: those are the loops the measured tail spent its requests on.
#
# The match is on the COMMAND WORD of each shell segment (after leading `VAR=value` assignments and
# launcher prefixes), never a token buried in an argument: `cat jest.config.js`, `grep pytest src/x`
# or `echo mvn` are reads/probes, not verification runs. The old substring regex marked them converged
# after any edit.
_SEGMENT_SPLIT_RX = re.compile(r"(?:\|\||&&|[;|()\n])")
_ENV_ASSIGN_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_PREFIXES = frozenset({"env", "time", "command", "exec", "sudo", "nice", "nohup"})
_TEST_PROGRAMS = frozenset({
    "pytest", "py.test", "unittest", "nox", "tox", "jest", "vitest", "mocha", "ava", "ctest",
})
_MAVEN_PROGRAMS = frozenset({"mvn", "mvn.cmd", "mvn.bat", "mvnw", "mvnw.cmd", "mvnw.bat"})
_GRADLE_PROGRAMS = frozenset({"gradlew", "gradlew.bat"})
_PACKAGE_RUNNERS = frozenset({"npm", "yarn", "pnpm"})
_NPX_PROGRAMS = frozenset({"npx", "bunx", "pnpx"})
# Scripts a `node <script>` line runs to execute a test suite.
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


def _program_name(word: str) -> str:
    """The bare lower-cased program name of one path-ish word (a path to gradlew.bat -> gradlew.bat)."""
    text = str(word or "").strip().strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return text.removesuffix(".exe")


def _is_python(program: str) -> bool:
    return program in ("python", "py") or bool(re.fullmatch(r"python\d+(?:\.\d+)?", program))


def _positionals(args: list[str], value_flags: frozenset[str] = frozenset(), skip_plus: bool = False) -> list[str]:
    """Non-flag words, dropping the value of the flags that take one."""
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
    """`python -m pytest|unittest`, `python bin/test`, `python setup.py test` — not `python -c` / a script."""
    index = 0
    while index < len(args):
        word = args[index]
        if word in ("-c",):
            return False
        if word == "-m":
            module = args[index + 1] if index + 1 < len(args) else ""
            return module.split(".", 1)[0] in _TEST_MODULES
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
    """`node --test` / `node <path>/jest.js` — not `node -e <probe>`."""
    index = 0
    while index < len(args):
        word = args[index]
        if word in ("--test",):
            return True
        if word in ("-e", "--eval", "-p", "--print"):
            return False
        if word in _NODE_FLAGS_WITH_VALUE:
            index += 2
            continue
        if word.startswith("-"):
            index += 1
            continue
        return _program_name(word) in _NODE_TEST_SCRIPTS
    return False


def _package_runner_runs_test(args: list[str]) -> bool:
    words = _positionals(args, _PACKAGE_FLAGS_WITH_VALUE)
    if not words:
        return False
    script = words[1] if len(words) > 1 else ""
    if words[0] == "test":
        return True
    if words[0] in ("run", "run-script"):
        return script == "test" or script.startswith("test:") or script.startswith("test-")
    return False


def _segment_is_verification(segment: str) -> bool:
    words = [part.strip("'\"") for part in str(segment or "").split()]
    while words:
        head = words[0]
        if _ENV_ASSIGN_RX.match(head):
            words.pop(0)
            continue
        program = _program_name(head)
        if program in _SHELL_PREFIXES:
            words.pop(0)
            while words and (words[0].startswith("-") or _ENV_ASSIGN_RX.match(words[0])):
                words.pop(0)
            continue
        break
    if not words:
        return False
    raw_program = words[0]
    program = _program_name(raw_program)
    args = words[1:]
    if program in _TEST_PROGRAMS or program in _MAVEN_PROGRAMS or program in _GRADLE_PROGRAMS:
        return True
    if raw_program.replace("\\", "/").lower().endswith("bin/test"):
        return True
    if program in _NPX_PROGRAMS:
        stripped = _positionals(args)
        return bool(stripped) and _segment_is_verification(" ".join(stripped))
    if program in _PACKAGE_RUNNERS:
        return _package_runner_runs_test(args)
    if program in ("go", "dotnet"):
        stripped = _positionals(args, frozenset({"-C"}))
        return bool(stripped) and stripped[0] == "test"
    if program == "cargo":
        stripped = _positionals(args, frozenset({"--manifest-path", "-Z"}), skip_plus=True)
        return bool(stripped) and stripped[0] == "test"
    if program == "make":
        stripped = _positionals(args, frozenset({"-C", "-f", "-I", "-j"}))
        return bool(stripped) and (stripped[0] in ("test", "check") or stripped[0].startswith("test"))
    if program == "setup.py":
        stripped = _positionals(args)
        return bool(stripped) and stripped[0].lower() == "test"
    if _is_python(program):
        return _python_runs_tests(args)
    if program == "node":
        return _node_runs_tests(args)
    return False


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

    enabled: bool = False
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
    """True when *command* runs a test suite / test-goal build (not a `node -e` probe).

    Any shell segment may be the verification run (`cd x && pytest -q`), but merely naming a test
    runner in an argument (`cat jest.config.js`, `grep pytest src`) is not one.
    """
    text = str(command or "")
    if not text.strip():
        return False
    return any(_segment_is_verification(segment) for segment in _SEGMENT_SPLIT_RX.split(text))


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
    """Whether a post-convergence call probes instead of finishing the job.

    Exploration tools always do, and so does any ``terminal`` command that is not a verification run:
    the measured tail answered the paused ``read_file`` with ``python -c`` / ``node -e`` probes, which
    cost exactly as much replayed context as the read the gate had refused.
    """
    if tool_name in EXPLORATION_TOOL_NAMES:
        return True
    if tool_name == "terminal":
        return not is_verification_command((args or {}).get("command"))
    return False


class ConvergenceTracker:
    """Per-session convergence state; lock-protected for concurrent tool batches."""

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
                # A failed patch changes nothing: only a landed edit reopens the run. An unreadable
                # (non-JSON) result is not evidence of a landed edit either.
                if payload and payload.get("success") is not False and not payload.get("error"):
                    self.edited = True
                    self.converged = False
                    self.calls_since_convergence = 0
                    self._notice_sent = False
                return ConvergenceObservation()

            if self.converged:
                if tool_name == "terminal" and is_verification_command(args.get("command")):
                    # The sanctioned loop: a passing re-run confirms, a failing one reopens the run.
                    if payload.get("exit_code") != 0:
                        self.converged = False
                        self.calls_since_convergence = 0
                        return ConvergenceObservation()
                    return ConvergenceObservation(
                        calls_since_convergence=self.calls_since_convergence)
                count = self.calls_since_convergence + 1
                # Only the pure exploration reads may be replaced by a refusal: they touch nothing
                # and the model can edit instead. A terminal command has already run by the time this
                # seam sees its result, so replacing that result would hide real output/side effects.
                if (budget.hard_gate and count > budget.max_calls
                        and tool_name in EXPLORATION_TOOL_NAMES):
                    # A refused call spends no unit, like the exploration budget's hard line.
                    return ConvergenceObservation(
                        blocked=True, calls_since_convergence=self.calls_since_convergence)
                self.calls_since_convergence = count
                over_budget = count > budget.max_calls
                if over_budget:
                    template = (_OVER_BUDGET_NOTICE_ON if budget.hard_gate
                                else _OVER_BUDGET_NOTICE_OFF)
                else:
                    template = _STILL_CALLING_NOTICE
                notice = template.format(count=count, max_calls=budget.max_calls)
                return ConvergenceObservation(notice="\n\n" + notice, calls_since_convergence=count)

            if (tool_name == "terminal" and self.edited
                    and payload.get("exit_code") == 0 and is_verification_command(args.get("command"))):
                self.converged = True
                self.verifications_passed += 1
                self.calls_since_convergence = 0
                command = str(args.get("command") or "").strip().splitlines()[0][:80]
                tail = (_GATE_ON_TAIL.format(max_calls=budget.max_calls) if budget.hard_gate
                        else _GATE_OFF_TAIL)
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

    The tool-executor seam (right after the exploration budget on both the concurrent and the
    sequential path). Non-string results (multimodal) and hand-built agent stubs without a tracker
    pass through untouched; a guardrail refusal is never re-judged.
    """
    from agent.tool_result_classification import is_guardrail_refusal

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
    if not outcome.notice:
        return result
    from agent.tool_result_json import attach_json_note
    return attach_json_note(result, "_convergence_notice", outcome.notice)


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
