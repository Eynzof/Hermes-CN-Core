"""Gentle notice when a test file is edited right after a verification run failed.

Root cause it targets: a model writes a regression test from its (wrong) reading of the
contract, pins that expectation, then patches the test's expected values whenever the code
disagrees, so its own suite "proves" the implementation. This is not a gate: nothing is refused
and nothing is hidden. One short reminder is attached to the successful edit result (at most
once per failed verification run): re-read the requirement and fix the implementation rather
than the expectation.

Wiring: the tool-executor seam next to ``convergence_gate``, on the single-agent tracker built
in ``agent_init._init_turn_state``. Hand-built agent stubs without the tracker pass through.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

# A path that names a test module / test file by common conventions (pytest, jest, go,
# JUnit, RSpec). Basename or a ``tests``/``__tests__``/``spec`` path component.
_TEST_PATH_RE = re.compile(
    r"(^|[/\\])(tests?|__tests__|spec|specs)([/\\]|$)"
    r"|(^|[/\\_.-])(test|tests|spec|check)([_.-]|$)",
    re.IGNORECASE,
)
_JAVA_TEST_RE = re.compile(r"[a-z0-9](Test|Tests|Spec)\.[A-Za-z0-9]+$")
_REMINDER_KEY = "_verification_reminder"
_JSON_DECODER = json.JSONDecoder()


def test_like_path(path: Any) -> bool:
    """True when *path* looks like a test file (conservative, name-based only)."""
    if not isinstance(path, str) or not path.strip():
        return False
    normalized = path.strip().replace("\\", "/")
    return bool(_TEST_PATH_RE.search(normalized) or _JAVA_TEST_RE.search(normalized))


def _leading_json_object(result: Any) -> Optional[tuple[dict, int, int]]:
    """The leading JSON object of a tool result as ``(payload, start, end)``.

    Only the FIRST JSON value is decoded: other executor seams (dedup / exploration
    reminders) may append text after the object, and that text must not hide the
    result's fields or be lost when a notice is attached.
    """
    if not isinstance(result, str):
        return None
    stripped = result.lstrip()
    start = len(result) - len(stripped)
    if not stripped.startswith("{"):
        return None
    try:
        payload, end = _JSON_DECODER.raw_decode(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload, start, start + end


def _result_payload(result: Any) -> Optional[dict]:
    parsed = _leading_json_object(result)
    return parsed[0] if parsed is not None else None


def _command_head(command: str, limit: int = 80) -> str:
    first = " ".join(str(command or "").split())
    return first if len(first) <= limit else first[: limit - 1] + "…"


def _edit_succeeded(tool_name: str, payload: dict) -> bool:
    """True only when the edit result positively reports a successful change."""
    if payload.get("success") is False or payload.get("error"):
        return False
    if tool_name == "write_file":
        # WriteResult carries the written byte count / modified paths on success;
        # a refusal or non-JSON answer carries neither.
        return "bytes_written" in payload or "files_modified" in payload
    return payload.get("success") is True


class SelfConfirmingTestTracker:
    """Per-session observation of failed verification -> test-file edit sequences."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_failed_command: str = ""
        self._warned = False

    def observe(self, tool_name: str, args: Optional[Mapping[str, Any]], result: Any) -> str:
        """Return a reminder to attach to *result*, or ``""``."""
        from agent.convergence_gate import is_verification_command

        args = args if isinstance(args, Mapping) else {}
        payload = _result_payload(result) or {}
        if tool_name == "terminal":
            command = str(args.get("command") or "")
            if is_verification_command(command):
                exit_code = payload.get("exit_code")
                if exit_code is None:
                    return ""  # refused / non-shell result: no outcome to record
                with self._lock:
                    if exit_code == 0:
                        self.last_failed_command = ""
                        self._warned = False
                    else:
                        self.last_failed_command = command
                        self._warned = False
            return ""
        if tool_name not in ("patch", "write_file"):
            return ""
        if not _edit_succeeded(tool_name, payload):
            return ""  # a failed or unconfirmed edit changed nothing
        path = args.get("path")
        if not test_like_path(path):
            return ""
        with self._lock:
            failed = self.last_failed_command
            if not failed or self._warned:
                return ""
            self._warned = True
        return (
            f"Verification reminder: this edit changed the test file `{path}` right after the "
            f"verification run `{_command_head(failed)}` failed. If you are changing an expected "
            "value or assertion to make that failure pass, re-read the requirement first and fix "
            "the implementation instead — a test edited only to match the code proves nothing. "
            "Never drop or weaken an assertion."
        )


def _attach_reminder(result: str, notice: str) -> str:
    parsed = _leading_json_object(result)
    if parsed is None:
        return f"{result}\n\n{notice}"
    payload, start, end = parsed
    payload[_REMINDER_KEY] = notice
    rendered = json.dumps(payload, ensure_ascii=False)
    if result[end:].strip():
        # Keep text another seam appended after the JSON object: splice the
        # re-serialized object in front of it instead of dropping the tail.
        return result[:start] + rendered + result[end:]
    return rendered


def self_confirming_test_gate(agent: Any, tool_name: str, args: Any, result: Any) -> Any:
    """Attach the gentle notice to one finished tool result (no refusal, never raises)."""
    tracker = getattr(agent, "_self_confirming_test_tracker", None)
    if tracker is None or not isinstance(result, str):
        return result
    try:
        notice = tracker.observe(tool_name, args if isinstance(args, Mapping) else None, result)
    except Exception as exc:  # health: allow BLE001 -- advisory bookkeeping must never break a tool result
        logger.debug("self-confirming test observation failed for %s: %s", tool_name, exc)
        return result
    return _attach_reminder(result, notice) if notice else result


__all__ = [
    "SelfConfirmingTestTracker",
    "self_confirming_test_gate",
    "test_like_path",
]
