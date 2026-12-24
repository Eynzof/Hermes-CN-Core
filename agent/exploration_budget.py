"""Per-session exploration budget: make the agent converge from "search the map" to "edit and test".

A coding session that keeps calling ``read_file`` / ``search_files`` without editing pays for every
extra lookup twice — the call itself and the replayed context it grows. Measured on a 28-task
benchmark, 40% of one client's tool calls were exploration (93 ``read_file`` + 66 ``search_files``
of 398), and the tasks it lost to the other client were exactly the ones with 15+ exploration calls
before the first edit.

This module is the deterministic counter behind the nudge. It is pure bookkeeping — no I/O, no
config reads in ``observe`` — and is consumed by the tool executor: an observation returns a notice
text to append to the newest tool result (cache-safe, same one-shot channel as the delegation
budget notice) and, once the hard line is crossed, a refusal for further ``search_files`` calls
until an edit resets the slate. ``read_file`` on a path this session has not read is never refused
(patch context must stay reachable).

Round 2 (the next benchmark run): 43% of the calls were still exploration against 19% for the other
client and the 8/16 lines never bit (T24 spent 21 tool calls, T30 14 reads + 2 searches), so the
lines moved down (5/10), a re-read of a file this session already read got its own notice, and past
the hard line a repeated read is refused too (a path this session has not read stays readable).

Config (``exploration_budget`` in config.yaml): ``enabled``, ``soft_calls``, ``hard_calls``,
``search_repeat_limit``, ``file_read_repeat_limit``, ``reads_per_dir_limit``, ``hard_gate``.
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

    enabled: bool = True
    soft_calls: int = DEFAULT_SOFT_CALLS
    hard_calls: int = DEFAULT_HARD_CALLS
    search_repeat_limit: int = DEFAULT_SEARCH_REPEAT_LIMIT
    file_read_repeat_limit: int = DEFAULT_FILE_READ_REPEAT_LIMIT
    reads_per_dir_limit: int = DEFAULT_READS_PER_DIR_LIMIT
    hard_gate: bool = True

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

    def blocked_result(self, tool_name: str, *, budget: ExplorationBudget) -> str:
        what = (f"read_file on {self.blocked_target} is paused" if self.blocked_target
                else f"{tool_name} is paused")
        return json.dumps({
            "success": False,
            "error": (
                f"{what}: {self.calls_since_edit} read/search calls since the last edit without "
                f"changing any file. Edit the file you already found (patch/write_file) to reset "
                f"the exploration budget."
            ),
            "exploration_budget": {
                "calls_since_edit": self.calls_since_edit,
                "hard_calls": budget.hard_calls,
                "reads_per_dir_limit": budget.reads_per_dir_limit,
                "search_repeat_limit": budget.search_repeat_limit,
            },
            "hint": (
                "You already have the evidence these calls keep returning. Apply the change you "
                "identified with patch (or write_file for a new file), then run the narrowest test; "
                "read_file on a path this session has not read stays available."
            ),
            "guardrail_refusal": True,
        }, ensure_ascii=False)


_SOFT_NOTICE = (
    "[exploration budget] {calls} read/search calls since the last edit. Stop exploring: edit the "
    "file you already found (patch/write_file), then run the narrowest test. The budget resets after "
    "an edit — search_files pauses at {hard} calls."
)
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

    def observe(self, tool_name: str, args: Optional[Mapping[str, Any]] = None) -> ExplorationObservation:
        """Account for one tool call; returns the notice / refusal to surface to the model."""
        budget = self.budget
        if not budget.enabled:
            return ExplorationObservation()
        args = args if isinstance(args, Mapping) else {}
        with self._lock:
            if tool_name in EDIT_TOOL_NAMES:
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
                    return ExplorationObservation(blocked=True, calls_since_edit=self.calls_since_edit)
                if path_key in self._reads_by_file:
                    return ExplorationObservation(
                        blocked=True, calls_since_edit=self.calls_since_edit, blocked_target=path_key)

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
            return ExplorationObservation(
                notice=("\n\n" + "\n".join(notices)) if notices else "",
                calls_since_edit=calls,
            )

    def _soft_notice(self) -> str:
        return _SOFT_NOTICE.format(calls=self.calls_since_edit, hard=self.budget.hard_calls)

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
        outcome = tracker.observe(tool_name, args if isinstance(args, dict) else None)
    except Exception as exc:  # health: allow BLE001 -- budget bookkeeping must never break a tool result
        logger.debug("exploration budget observation failed for %s: %s", tool_name, exc)
        return result
    if outcome.blocked:
        return outcome.blocked_result(tool_name, budget=tracker.budget)
    return result + outcome.notice if outcome.notice else result


__all__ = [
    "EDIT_TOOL_NAMES",
    "EXPLORATION_TOOL_NAMES",
    "ExplorationBudget",
    "ExplorationObservation",
    "ExplorationTracker",
    "build_tracker",
    "exploration_gate",
    "tracker_for",
]
