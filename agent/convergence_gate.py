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

Then the result carries a ``[converged]`` notice (the one-shot channel: the newest tool row is the
only mutable one, so the prompt-cache prefix holds). Past ``max_calls`` further tool calls the
exploration calls (``read_file`` / ``search_files``) AND terminal probes (any terminal command that
is not a test run: ``python -c`` / ``node -e`` / ``cat`` / ``grep`` ...) are answered with a
guardrail refusal (``guardrail_refusal``, so the failure counters stay clean) until a new edit
reopens the run; edits and verification commands are never refused, so an incomplete change can
still be finished.

Round 2 (hermes_defection.md 2026-12-24, defect 1): the gate only paused read_file/search_files, so
a converged model answered the pause with ``python -c`` / ``node -e`` probes — 23 probe requests
across 8 runs burned 348,821 tokens (16.1% of the run's total). A terminal probe now spends the same
budget as a read, and a verification command that FAILS after convergence reopens the run (the edit
is not verified after all).

Config (``convergence_gate`` in config.yaml): ``enabled``, ``max_calls``, ``hard_gate``.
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
_VERIFY_COMMAND_RE = re.compile(
    r"(?<![\w-])("
    r"pytest|py\.test|unittest|nox|tox|"
    r"jest|vitest|mocha|ava|node\s+--test|npm\s+(?:run\s+)?test|yarn\s+test|pnpm\s+(?:run\s+)?test|"
    r"mvn(?:\.cmd)?|gradlew?(?:\.bat)?|"
    r"go\s+test|cargo\s+test|dotnet\s+test|ctest|"
    r"bin/test|setup\.py\s+test|make\s+(?:test|check)"
    r")(?![\w-])"
)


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
    hard_gate: bool = True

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
    """True when *command* runs a test suite / test-goal build (not a `node -e` probe)."""
    return bool(_VERIFY_COMMAND_RE.search(str(command or "")))


def _result_payload(result: Any) -> dict:
    """The tool result as a dict, or ``{}`` (results are JSON strings from the tool layer)."""
    if not isinstance(result, str) or not result.startswith("{"):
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
                "patch/write_file and a verification command still run; read_file/search_files and "
                "terminal probes (python -c, node -e, cat, grep) are paused until a new edit or a "
                "verification command reopens the run."
            ),
            "guardrail_refusal": True,
        }, ensure_ascii=False)


_CONVERGED_NOTICE = (
    "[converged] {command} passed after your edit. If the requested change is complete, answer now "
    "— stop probing. After {max_calls} more tool call(s), read/search and terminal probes pause; "
    "patch/write_file and verification commands keep working."
)
_STILL_CALLING_NOTICE = (
    "[converged] {count} tool call(s) since the verification passed. Nothing is pending: answer now, "
    "or make one edit if a requirement is still unmet."
)
_OVER_BUDGET_NOTICE = (
    "[converged] {count} tool call(s) since the verification passed — over the {max_calls} allowed. "
    "Answer now with what changed and what is verified: read/search and terminal probes are paused, "
    "only patch/write_file and a verification command still run."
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
                # A failed patch changes nothing: only a landed edit reopens the run.
                if payload.get("success") is not False and not payload.get("error"):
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
                if (budget.hard_gate and count > budget.max_calls
                        and is_probe_call(tool_name, args)):
                    # A refused probe spends no unit, like the exploration budget's hard line.
                    return ConvergenceObservation(
                        blocked=True, calls_since_convergence=self.calls_since_convergence)
                self.calls_since_convergence = count
                notice = (_OVER_BUDGET_NOTICE.format(count=count, max_calls=budget.max_calls)
                          if count > budget.max_calls
                          else _STILL_CALLING_NOTICE.format(count=count))
                return ConvergenceObservation(notice="\n\n" + notice, calls_since_convergence=count)

            if (tool_name == "terminal" and self.edited
                    and payload.get("exit_code") == 0 and is_verification_command(args.get("command"))):
                self.converged = True
                self.verifications_passed += 1
                self.calls_since_convergence = 0
                command = str(args.get("command") or "").strip().splitlines()[0][:80]
                return ConvergenceObservation(
                    notice="\n\n" + _CONVERGED_NOTICE.format(command=command, max_calls=budget.max_calls))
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
