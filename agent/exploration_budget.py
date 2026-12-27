"""Per-session exploration budget: nudge broad read/search streaks to focus and converge.

Every extra ``read_file`` / ``search_files`` call pays twice — the call itself and the replayed
context it grows on every later request. This module is deterministic, lock-protected bookkeeping
(no I/O, no config reads inside ``observe``) consumed by the tool executor:

* Soft notices append to the newest tool result (cache-safe: only the newest tool row is mutated)
  at ``soft_calls`` (default 5), ``DEFAULT_FIRST_EDIT_CALLS`` (8), and on repeated searches of the
  same target, repeated reads of the same file, or heavy reading in one directory.
* Soft notices are phrased to work cleanly for both editing tasks and read-only research/Q&A
  tasks — urging focus on core files or synthesizing an answer rather than blindly demanding edits.
* ``hard_gate`` is opt-in and **off by default** so a session is never blocked mid-task to save
  tokens. When turned on, crossing ``hard_calls`` refuses further ``search_files`` and repeated
  reads of already-read paths (naming the already-read ``path:line`` pointers in context) while
  keeping fresh unread paths readable.
* A failed or non-JSON ``patch`` / ``write_file`` result does not reset the budget.

Config (``exploration_budget`` in config.yaml): ``enabled``, ``soft_calls``, ``hard_calls``,
``search_repeat_limit``, ``file_read_repeat_limit``, ``reads_per_dir_limit``, ``hard_gate`` (default false).
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger("hermes.exploration_budget")

EXPLORATION_TOOL_NAMES = frozenset({"read_file", "search_files"})
EDIT_TOOL_NAMES = frozenset({"patch", "write_file"})

DEFAULT_SOFT_CALLS = 5
DEFAULT_HARD_CALLS = 10
DEFAULT_SEARCH_REPEAT_LIMIT = 2
DEFAULT_FILE_READ_REPEAT_LIMIT = 2
DEFAULT_READS_PER_DIR_LIMIT = 6
DEFAULT_FIRST_EDIT_CALLS = 8
MAX_POINTER_PATHS = 3


def _int_at_least(value: Any, default: int, minimum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= minimum else default


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


@dataclass(frozen=True)
class ExplorationBudget:
    """Resolved knobs for one session (clamped; a typo falls back to the default)."""

    enabled: bool = True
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
    """What the executor should do with one tool call's outcome."""

    notice: str = ""
    blocked: bool = False
    calls_since_edit: int = 0
    blocked_target: str = ""
    already_read: tuple[str, ...] = ()

    def blocked_result(self, tool_name: str, *, budget: ExplorationBudget) -> str:
        what = (f"read_file on {self.blocked_target} is paused" if self.blocked_target
                else f"{tool_name} is paused")
        where = ""
        if self.already_read:
            where = (" You already have these in context: " + ", ".join(self.already_read)
                     + " — patch the one that needs the change (reference it as path:line) "
                     "or answer directly from what you have.")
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
                "identified with patch (or write_file for a new file) and run the narrowest test, "
                "or synthesize your answer directly if this is a read-only question. Terminal probes "
                "(python -c, node -e, cat, grep) are NOT an exemption — they replay the same context. "
                "read_file on a path this session has not read stays available."
            ),
            "guardrail_refusal": True,
        }, ensure_ascii=False)


_NEUTRAL_GUIDANCE = (
    "Check which evidence is still missing. Continue targeted reads if needed. "
    "For read-only work, answer when the evidence is sufficient."
)
_SOFT_NOTICE = (
    "[exploration budget] {calls} read/search calls in the current exploration streak. "
    "Check which evidence is still missing. Continue targeted reads if needed. "
    "For read-only work, answer when the evidence is sufficient"
)
_SOFT_NOTICE_TAIL_ON = " — search_files pauses at {hard} calls."
_SOFT_NOTICE_TAIL_OFF = "."
_SEARCH_REPEAT_NOTICE = (
    "[exploration budget] Repeated search #{count} with the same query under {target}. "
    + _NEUTRAL_GUIDANCE
)
_FILE_REPEAT_NOTICE = (
    "[exploration budget] {path} has been read {count} times with overlapping or unbounded "
    "ranges in the current streak. " + _NEUTRAL_GUIDANCE
)
_READ_REPEAT_NOTICE = (
    "[exploration budget] {count} read_file calls in {directory} in the current streak. "
    + _NEUTRAL_GUIDANCE
)
_FIRST_EDIT_NOTICE = (
    "[exploration budget] {calls} read/search calls without an edit in this session. "
    + _NEUTRAL_GUIDANCE
    + "{tail}"
)
_FIRST_EDIT_TAIL_ON = " search_files pauses at {hard} calls."
_FIRST_EDIT_TAIL_OFF = ""


def _edit_landed(result: Any) -> bool:
    """Whether a patch/write_file result shows a landed edit (unreadable/non-JSON is not evidence)."""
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


def _positive_int(raw: Any) -> Optional[int]:
    """Parse a positive integer without accepting booleans or truncating floats."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            value = int(stripped)
        except ValueError:
            return None
        return value if value >= 1 else None
    return None


def _read_bounded_interval(args: Mapping[str, Any]) -> Optional[tuple[int, int]]:
    """Return half-open ``[offset, offset + limit)`` when both bounds are positive integers."""
    offset = _positive_int(args.get("offset"))
    limit = _positive_int(args.get("limit"))
    if offset is None or limit is None:
        return None
    return (offset, offset + limit)


def _intervals_disjoint(interval: tuple[int, int], prior: list[tuple[int, int]]) -> bool:
    start, end = interval
    return all(end <= prev_start or prev_end <= start for prev_start, prev_end in prior)


def _search_query_key(args: Mapping[str, Any], path_key: str) -> str:
    """Canonical key distinguishing search queries by target, pattern/query, glob, mode, pagination, and order."""
    raw_target = str(args.get("target") or "content").strip().lower()
    target = {"grep": "content", "find": "files"}.get(raw_target, raw_target)
    raw_pattern = args.get("pattern")
    if raw_pattern is None:
        raw_pattern = args.get("query")
    pattern = "" if raw_pattern is None else str(raw_pattern)
    raw_glob = args.get("file_glob")
    file_glob = "" if raw_glob is None else str(raw_glob).strip()
    output_mode = str(args.get("output_mode") or "content").strip().lower()
    offset = _int_at_least(args.get("offset"), 0, 0)
    order = str(args.get("order") or "discovery").strip().lower()
    return json.dumps([path_key, target, pattern, file_glob, output_mode, offset, order], ensure_ascii=False)


def _read_offset_line(args: Mapping[str, Any]) -> Optional[int]:
    raw = args.get("offset")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        line = int(raw)
    except (TypeError, ValueError):
        return None
    return line if line > 1 else None


class ExplorationTracker:
    """Per-session exploration counters; lock-protected for concurrent tool batches."""

    def __init__(self, budget: Optional[ExplorationBudget] = None) -> None:
        self.budget = budget or ExplorationBudget()
        self._lock = threading.Lock()
        self.calls_since_edit = 0
        self.edits = 0
        self._searches_by_target: dict[str, int] = {}
        self._searches_by_query: dict[str, int] = {}
        self._reads_by_dir: dict[str, int] = {}
        self._reads_by_file: dict[str, int] = {}
        self._read_intervals_by_file: dict[str, list[tuple[int, int]]] = {}
        self._unbounded_read_files: set[str] = set()
        self._overlapping_reads_by_file: dict[str, int] = {}
        self._last_line_by_file: dict[str, Optional[int]] = {}
        self._soft_notified = False
        self._first_edit_notified = False
        self._repeat_notified: set[str] = set()
        self._dir_notified: set[str] = set()
        self._file_notified: set[str] = set()

    def reset(self) -> None:
        """Drop every counter (an edit landed, or a new session began)."""
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self.calls_since_edit = 0
        self._searches_by_target.clear()
        self._searches_by_query.clear()
        self._reads_by_dir.clear()
        self._reads_by_file.clear()
        self._read_intervals_by_file.clear()
        self._unbounded_read_files.clear()
        self._overlapping_reads_by_file.clear()
        self._last_line_by_file.clear()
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

    def _pointer_paths(self) -> tuple[str, ...]:
        """The files this budget period already read, newest last (formatted as ``path:line`` when offset > 1)."""
        recent = list(self._reads_by_file)[-MAX_POINTER_PATHS:]
        out: list[str] = []
        for path_key in recent:
            line = self._last_line_by_file.get(path_key)
            out.append(f"{path_key}:{line}" if line else path_key)
        return tuple(out)

    def _check_hard_gate_locked(
        self, budget: ExplorationBudget, tool_name: str, path_key: str,
    ) -> Optional[ExplorationObservation]:
        if not (budget.hard_gate and self.calls_since_edit >= budget.hard_calls):
            return None
        if tool_name == "search_files":
            return ExplorationObservation(
                blocked=True, calls_since_edit=self.calls_since_edit,
                already_read=self._pointer_paths())
        if path_key in self._reads_by_file:
            return ExplorationObservation(
                blocked=True, calls_since_edit=self.calls_since_edit, blocked_target=path_key,
                already_read=self._pointer_paths())
        return None

    def _record_target_notices_locked(
        self, budget: ExplorationBudget, tool_name: str, args: Mapping[str, Any], path_key: str,
    ) -> list[str]:
        notices: list[str] = []
        if tool_name == "search_files":
            self._bump(self._searches_by_target, path_key)
            query_key = _search_query_key(args, path_key)
            repeat = self._bump(self._searches_by_query, query_key)
            if repeat == budget.search_repeat_limit and query_key not in self._repeat_notified:
                self._repeat_notified.add(query_key)
                notices.append(_SEARCH_REPEAT_NOTICE.format(count=repeat, target=path_key))
            return notices

        reads = self._bump(self._reads_by_file, path_key)
        # Re-reading an already-seen path makes it the most recent one for _pointer_paths.
        self._reads_by_file.pop(path_key, None)
        self._reads_by_file[path_key] = reads
        self._last_line_by_file[path_key] = _read_offset_line(args)

        interval = _read_bounded_interval(args)
        prior_intervals = self._read_intervals_by_file.get(path_key)
        is_first_read = reads == 1
        provably_disjoint = (
            not is_first_read
            and interval is not None
            and path_key not in self._unbounded_read_files
            and _intervals_disjoint(interval, prior_intervals or [])
        )
        if interval is not None:
            self._read_intervals_by_file.setdefault(path_key, []).append(interval)
        else:
            self._unbounded_read_files.add(path_key)

        if is_first_read:
            overlap_reads = self._bump(self._overlapping_reads_by_file, path_key)
        elif provably_disjoint:
            overlap_reads = self._overlapping_reads_by_file.get(path_key, 1)
        else:
            overlap_reads = self._bump(self._overlapping_reads_by_file, path_key)

        if (
            not provably_disjoint
            and overlap_reads >= budget.file_read_repeat_limit
            and path_key not in self._file_notified
        ):
            self._file_notified.add(path_key)
            notices.append(_FILE_REPEAT_NOTICE.format(path=path_key, count=reads))

        directory = _target_dir(args.get("path"))
        dir_reads = self._bump(self._reads_by_dir, directory)
        if dir_reads == budget.reads_per_dir_limit and directory not in self._dir_notified:
            self._dir_notified.add(directory)
            notices.append(_READ_REPEAT_NOTICE.format(count=dir_reads, directory=directory))
        return notices

    def observe(
        self, tool_name: str, args: Optional[Mapping[str, Any]] = None, result: Any = None,
    ) -> ExplorationObservation:
        """Account for one tool call; returns the notice / refusal to surface to the model."""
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
            refused = self._check_hard_gate_locked(budget, tool_name, path_key)
            if refused is not None:
                return refused

            self.calls_since_edit += 1
            calls = self.calls_since_edit
            notices = self._record_target_notices_locked(budget, tool_name, args, path_key)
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
    """The agent's tracker, or ``None`` when the agent never initialised one."""
    tracker = getattr(agent, "_exploration_tracker", None)
    return tracker if isinstance(tracker, ExplorationTracker) else None


def build_tracker(config: Any = None) -> ExplorationTracker:
    """The session tracker for *config* (the whole config dict; ``None`` reads config.yaml)."""
    return ExplorationTracker(ExplorationBudget.from_config(config))


def exploration_gate(agent: Any, tool_name: str, args: Any, result: Any) -> Any:
    """Apply the session's exploration budget to one finished tool call."""
    from tools.results import is_guardrail_refusal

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
    return result + outcome.notice if outcome.notice else result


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
