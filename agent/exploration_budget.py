"""Per-session exploration budget: make the agent converge from "search the map" to "edit and test".

A coding session that keeps calling ``read_file`` / ``search_files`` without editing pays for every
extra lookup twice — the call itself and the replayed context it grows. Measured on a 28-task
benchmark, 40% of one client's tool calls were exploration (93 ``read_file`` + 66 ``search_files``
of 398), and the tasks it lost to the other client were exactly the ones with 15+ exploration calls
before the first edit.

  Opt-in via ``enabled: true`` (off by default; ``tool_loop_guardrails`` still catches exact loops).
  This module is the deterministic counter behind the nudge. It is pure bookkeeping — no I/O, no
  config reads in ``observe`` — and is consumed by the tool executor: the gate attaches a notice
  inside the newest tool result's JSON under ``_exploration_notice`` (never raw text after ``}``;
  cache-safe) and, once the hard line is crossed (opt-in ``hard_gate``), returns a refusal for
  ``search_files`` calls until an edit resets the slate. ``read_file`` on an unread path is never refused.

Round 2 (the next benchmark run): 43% of the calls were still exploration against 19% for the other
client and the 8/16 lines never bit (T24 spent 21 tool calls, T30 14 reads + 2 searches), so the
lines moved down (5/10), a re-read of a file this session already read got its own notice, and past
the hard line a repeated read is refused too (a path this session has not read stays readable).

Round 3 (hermes_defection.md 2026-12-24, defect 2): the measured run still made 132/267 calls
exploration (49.4%), first-edit latency averaged 21,129 tokens, the hard line fired 3 times in 28
runs, and a refused read was answered with twice as many ``node -e`` probes. So (a) the refusal now
names the files already in context (they ARE the evidence the call was looking for) instead of only
saying "reset the budget", and says in as many words that terminal probes are no exemption; (b) before
the session's FIRST edit the soft line bites earlier — :data:`DEFAULT_FIRST_EDIT_CALLS` read/search
calls without any edit force a notice even when ``soft_calls`` already fired.

``hard_gate`` is an OPT-IN refusal and is **off by default**: finishing the task comes before saving
tokens, so a session is never refused a read/search mid-task unless the operator turns it on. A
failed edit does not reset the budget (nothing changed on disk).

  Config (``exploration_budget`` in config.yaml): ``enabled`` (default false), ``soft_calls``,
  ``hard_calls``, ``search_repeat_limit``, ``file_read_repeat_limit``, ``reads_per_dir_limit``,
  ``hard_gate`` (default false).
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger("hermes.exploration_budget")

# Tools that count as exploration (locating / reading) and as progress (an edit resets the budget).
EXPLORATION_TOOL_NAMES = frozenset({"read_file", "search_files"})
EDIT_TOOL_NAMES = frozenset({"patch", "write_file"})

DEFAULT_SOFT_CALLS = 5
DEFAULT_HARD_CALLS = 10
DEFAULT_SEARCH_REPEAT_LIMIT = 2
DEFAULT_FILE_READ_REPEAT_LIMIT = 2
DEFAULT_READS_PER_DIR_LIMIT = 6
# Before the first edit of a session there is nothing to go back to: a read-only streak longer than
# this gets its own notice even when the soft line already fired (hermes_defection.md defect 2: T30
# spent 166,878 tokens before its first patch).
DEFAULT_FIRST_EDIT_CALLS = 8
# How many already-read paths a refusal names (the model's own evidence, not a new lookup).
MAX_POINTER_PATHS = 3


def _int_at_least(value: Any, default: int, minimum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= minimum else default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


@dataclass(frozen=True)
class ExplorationBudget:
    """Resolved knobs for one session (clamped; a typo falls back to the default)."""

    enabled: bool = False
    soft_calls: int = DEFAULT_SOFT_CALLS
    hard_calls: int = DEFAULT_HARD_CALLS
    search_repeat_limit: int = DEFAULT_SEARCH_REPEAT_LIMIT
    file_read_repeat_limit: int = DEFAULT_FILE_READ_REPEAT_LIMIT
    reads_per_dir_limit: int = DEFAULT_READS_PER_DIR_LIMIT
    # Opt-in refusal; off by default so a running session is never refused mid-task.
    hard_gate: bool = False

    @classmethod
    def from_mapping(cls, data: Any) -> ExplorationBudget:
        """Build from the ``exploration_budget`` config section; never raises."""
        if not isinstance(data, Mapping):
            return cls()
        defaults = cls()
        soft = _int_at_least(data.get("soft_calls"), defaults.soft_calls, 1)
        hard = max(soft, _int_at_least(data.get("hard_calls"), defaults.hard_calls, 1))
        return cls(
            enabled=_as_bool(data.get("enabled"), defaults.enabled),
            soft_calls=soft,
            hard_calls=hard,
            search_repeat_limit=_int_at_least(
                data.get("search_repeat_limit"), defaults.search_repeat_limit, 1),
            file_read_repeat_limit=_int_at_least(
                data.get("file_read_repeat_limit"), defaults.file_read_repeat_limit, 1),
            reads_per_dir_limit=_int_at_least(
                data.get("reads_per_dir_limit"), defaults.reads_per_dir_limit, 1),
            hard_gate=_as_bool(data.get("hard_gate"), defaults.hard_gate),
        )

    @classmethod
    def from_config(cls, config: Any = None) -> ExplorationBudget:
        """Read ``exploration_budget`` from *config* (whole config dict), else from disk."""
        if config is None:
            try:
                from hermes_cli.config import load_config_readonly
                config = load_config_readonly()
            except Exception:  # health: allow BLE001 -- an unreadable config keeps the defaults
                config = {}
        section = config.get("exploration_budget") if isinstance(config, Mapping) else None
        return cls.from_mapping(section)


@dataclass(frozen=True)
class ExplorationObservation:
    """What the executor should do with one tool call's outcome.

    ``notice`` is appended to the tool result; ``blocked`` replaces the result with a guardrail
    refusal (``blocked_result``) and stops the call from spending another exploration unit.
    """

    notice: str = ""
    blocked: bool = False
    calls_since_edit: int = 0
    blocked_target: str = ""
    # Paths this budget period already read: the evidence a refused call was looking for.
    already_read: tuple[str, ...] = ()

    def blocked_result(self, tool_name: str, *, budget: ExplorationBudget) -> str:
        what = (f"read_file on {self.blocked_target} is paused" if self.blocked_target
                else f"{tool_name} is paused")
        where = ""
        if self.already_read:
            where = (" You already have these in context: " + ", ".join(self.already_read)
                     + " — patch the one that needs the change (reference it as path:line).")
        return json.dumps({
            "success": False,
            "error": (
                f"{what}: {self.calls_since_edit} read/search calls since the last edit without "
                f"changing any file.{where} patch/write_file resets the exploration budget."
            ),
            "exploration_budget": {
                "calls_since_edit": self.calls_since_edit,
                "hard_calls": budget.hard_calls,
                "reads_per_dir_limit": budget.reads_per_dir_limit,
                "search_repeat_limit": budget.search_repeat_limit,
                "already_read": list(self.already_read),
            },
            "hint": (
                "You already have the evidence these calls keep returning. Apply the change you "
                "identified with patch (or write_file for a new file), then run the narrowest test "
                "against the files named above. Terminal probes (python -c, node -e, cat, grep) are "
                "NOT an exemption — they replay the same context and cost the same. read_file on a "
                "path this session has not read stays available."
            ),
            "guardrail_refusal": True,
        }, ensure_ascii=False)


_SOFT_NOTICE = (
    "[exploration budget] {calls} read/search calls since the last edit. Stop exploring: edit the "
    "file you already found (patch/write_file), then run the narrowest test. The budget resets after "
    "an edit"
)
_SOFT_NOTICE_TAIL_ON = " — search_files pauses at {hard} calls."
_SOFT_NOTICE_TAIL_OFF = "."
_SEARCH_REPEAT_NOTICE = (
    "[exploration budget] This is search #{count} over the same target ({target}). The matches are "
    "already in context: read one hit and edit it instead of widening the search."
)
_FILE_REPEAT_NOTICE = (
    "[exploration budget] {path} has been read {count} times with no edit in between. Its content is "
    "already in context — patch it, or read a different file."
)
_READ_REPEAT_NOTICE = (
    "[exploration budget] {count} read_file calls in {directory} without an edit. The files you "
    "already read are in context — patch the one that needs the change."
)
_FIRST_EDIT_NOTICE = (
    "[exploration budget] {calls} read/search calls and no edit yet. Stop reading and make the first "
    "change now: patch the file you already found, then run the narrowest test. Terminal probes "
    "(python -c, node -e, cat, grep) are not a way around this budget.{tail}"
)
_FIRST_EDIT_TAIL_ON = " search_files pauses at {hard} calls."
_FIRST_EDIT_TAIL_OFF = ""


def _edit_landed(result: Any) -> bool:
    """Whether a patch/write_file result shows a landed edit (an unreadable result is not evidence)."""
    if not isinstance(result, str) or not result.lstrip().startswith("{"):
        return False
    try:
        payload = json.loads(result)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or not payload:
        return False
    return payload.get("success") is not False and not payload.get("error")


def _target_dir(path: Any) -> str:
    text = str(path or ".").replace("\\", "/").strip()
    if not text:
        return "."
    stripped = text.rstrip("/")
    if "/" not in stripped:
        return "."
    return stripped.rsplit("/", 1)[0] or "/"


def _target_key(path: Any) -> str:
    text = str(path or ".").replace("\\", "/").strip().rstrip("/")
    return text or "."


class ExplorationTracker:
    """Per-session exploration counters; lock-protected for concurrent tool batches."""

    def __init__(self, budget: Optional[ExplorationBudget] = None) -> None:
        self.budget = budget or ExplorationBudget()
        self._lock = threading.Lock()
        self.calls_since_edit = 0
        self.edits = 0
        self._searches_by_target: dict[str, int] = {}
        self._reads_by_dir: dict[str, int] = {}
        self._reads_by_file: dict[str, int] = {}
        self._soft_notified = False
        self._first_edit_notified = False
        self._repeat_notified: set[str] = set()
        self._dir_notified: set[str] = set()
        self._file_notified: set[str] = set()

    # ── lifecycle ───────────────────────────────────────────────────────────

    def reset(self) -> None:
        """Drop every counter (an edit landed, or a new session began)."""
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self.calls_since_edit = 0
        self._searches_by_target.clear()
        self._reads_by_dir.clear()
        self._reads_by_file.clear()
        self._soft_notified = False
        self._first_edit_notified = False
        self._repeat_notified.clear()
        self._dir_notified.clear()
        self._file_notified.clear()

    def snapshot(self) -> dict[str, Any]:
        """Plain dict for tests / diagnostics."""
        with self._lock:
            return {
                "calls_since_edit": self.calls_since_edit,
                "edits": self.edits,
                "searches_by_target": dict(self._searches_by_target),
                "reads_by_dir": dict(self._reads_by_dir),
                "reads_by_file": dict(self._reads_by_file),
            }

    # ── observation ─────────────────────────────────────────────────────────

    def _pointer_paths(self) -> tuple[str, ...]:
        """The files this budget period already read, newest last — the refusal's where-to-edit."""
        return tuple(list(self._reads_by_file)[-MAX_POINTER_PATHS:])

    def observe(self, tool_name: str, args: Optional[Mapping[str, Any]] = None,
                result: Any = None) -> ExplorationObservation:
        """Account for one tool call; returns the notice / refusal to surface to the model.

        ``result`` is optional: when given, an edit only resets the budget when it actually landed
        (a failed patch changes nothing on disk); a direct tracker call without a result keeps the
        old "the edit tool was called" semantics.
        """
        budget = self.budget
        if not budget.enabled:
            return ExplorationObservation()
        args = args if isinstance(args, Mapping) else {}
        with self._lock:
            if tool_name in EDIT_TOOL_NAMES:
                if result is not None and not _edit_landed(result):
                    return ExplorationObservation(calls_since_edit=self.calls_since_edit)
                self.edits += 1
                self._reset_locked()
                return ExplorationObservation(calls_since_edit=0)
            if tool_name not in EXPLORATION_TOOL_NAMES:
                return ExplorationObservation(calls_since_edit=self.calls_since_edit)

            path_key = _target_key(args.get("path"))
            # A hard-line call is refused and does not spend another unit, so a model that ignores
            # the notice cannot walk the counter past the line forever: search_files always, and a
            # read_file of a file this budget period already read (an unchanged path whose content is
            # still in context) — a path it has not opened yet stays readable.
            if budget.hard_gate and self.calls_since_edit >= budget.hard_calls:
                if tool_name == "search_files":
                    return ExplorationObservation(
                        blocked=True, calls_since_edit=self.calls_since_edit,
                        already_read=self._pointer_paths())
                if path_key in self._reads_by_file:
                    return ExplorationObservation(
                        blocked=True, calls_since_edit=self.calls_since_edit, blocked_target=path_key,
                        already_read=self._pointer_paths())

            self.calls_since_edit += 1
            calls = self.calls_since_edit
            notices: list[str] = []

            if tool_name == "search_files":
                repeat = self._bump(self._searches_by_target, path_key)
                if repeat == budget.search_repeat_limit and path_key not in self._repeat_notified:
                    self._repeat_notified.add(path_key)
                    notices.append(_SEARCH_REPEAT_NOTICE.format(count=repeat, target=path_key))
            else:
                reads = self._bump(self._reads_by_file, path_key)
                # Re-reading an already-seen path makes it the most recent one for _pointer_paths.
                self._reads_by_file.pop(path_key, None)
                self._reads_by_file[path_key] = reads
                if reads == budget.file_read_repeat_limit and path_key not in self._file_notified:
                    self._file_notified.add(path_key)
                    notices.append(_FILE_REPEAT_NOTICE.format(path=path_key, count=reads))
                directory = _target_dir(args.get("path"))
                dir_reads = self._bump(self._reads_by_dir, directory)
                if dir_reads == budget.reads_per_dir_limit and directory not in self._dir_notified:
                    self._dir_notified.add(directory)
                    notices.append(_READ_REPEAT_NOTICE.format(count=dir_reads, directory=directory))

            if calls >= budget.soft_calls and not self._soft_notified:
                self._soft_notified = True
                notices.append(self._soft_notice())
            if (not self.edits and not self._first_edit_notified
                    and calls >= max(budget.soft_calls, DEFAULT_FIRST_EDIT_CALLS)):
                self._first_edit_notified = True
                tail = (_FIRST_EDIT_TAIL_ON.format(hard=budget.hard_calls) if budget.hard_gate
                        else _FIRST_EDIT_TAIL_OFF)
                notices.append(_FIRST_EDIT_NOTICE.format(calls=calls, tail=tail))
            return ExplorationObservation(
                notice=("\n\n" + "\n".join(notices)) if notices else "",
                calls_since_edit=calls,
            )

    def _soft_notice(self) -> str:
        tail = (_SOFT_NOTICE_TAIL_ON.format(hard=self.budget.hard_calls) if self.budget.hard_gate
                else _SOFT_NOTICE_TAIL_OFF)
        return _SOFT_NOTICE.format(calls=self.calls_since_edit) + tail

    @staticmethod
    def _bump(counter: dict[str, int], key: str) -> int:
        count = counter.get(key, 0) + 1
        counter[key] = count
        return count


def tracker_for(agent: Any) -> Optional[ExplorationTracker]:
    """The agent's tracker, or ``None`` when the agent never initialised one.

    Mirrors ``agent.tool_executor._dedup_reminder``'s getattr guard: hand-built agent stubs in
    tests (and any dispatch path that skipped full init) simply skip the budget.
    """
    tracker = getattr(agent, "_exploration_tracker", None)
    return tracker if isinstance(tracker, ExplorationTracker) else None


def build_tracker(config: Any = None) -> ExplorationTracker:
    """The session tracker for *config* (the whole config dict; ``None`` reads config.yaml)."""
    return ExplorationTracker(ExplorationBudget.from_config(config))


def exploration_gate(agent: Any, tool_name: str, args: Any, result: Any) -> Any:
    """Apply the session's exploration budget to one finished tool call.

    The tool-executor seam (called right after the dedup reminder on both the concurrent and the
    sequential path): counts ``read_file``/``search_files`` since the last edit, resets on
    ``patch``/``write_file``. Past the soft line the notice is appended to THIS result (cache-safe:
    the newest tool row is the only mutable one); past the hard line ``search_files`` is answered
    with a guardrail refusal (``guardrail_refusal`` keeps it out of the failure counters) until an
    edit resets the budget. Non-string results (multimodal) and hand-built agent stubs without a
    tracker pass through untouched.
    """
    from agent.tool_result_classification import is_guardrail_refusal

    tracker = tracker_for(agent)
    if tracker is None or not isinstance(result, str) or is_guardrail_refusal(result):
        return result
    try:
        outcome = tracker.observe(tool_name, args if isinstance(args, dict) else None, result)
    except Exception as exc:  # health: allow BLE001 -- budget bookkeeping must never break a tool result
        logger.debug("exploration budget observation failed for %s: %s", tool_name, exc)
        return result
    if outcome.blocked:
        return outcome.blocked_result(tool_name, budget=tracker.budget)
    if not outcome.notice:
        return result
    from agent.tool_result_json import attach_json_note
    return attach_json_note(result, "_exploration_notice", outcome.notice)


__all__ = [
    "DEFAULT_FIRST_EDIT_CALLS",
    "EDIT_TOOL_NAMES",
    "EXPLORATION_TOOL_NAMES",
    "ExplorationBudget",
    "ExplorationObservation",
    "ExplorationTracker",
    "build_tracker",
    "exploration_gate",
    "tracker_for",
]
