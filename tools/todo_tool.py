"""Todo tool: in-memory, revisioned task list for multi-step work. State lives on the
AIAgent (one per session), is re-injected after context compression, and every write bumps
a monotonic revision so UI clients can reject stale updates. One ``todo_list`` tool: pass
``todos`` to write, omit to read; every call returns the full list. No system-prompt mutation."""

import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

VALID_STATUSES = {"pending", "in_progress", "completed", "cancelled"}
# The list is re-read after every compression (format_for_injection), so unbounded
# content/count would defeat the compression it rides through. Caps apply equally to
# model-authored items and caller-replayed API history.
MAX_TODO_CONTENT_CHARS = 4000
MAX_TODO_ITEMS = 256
# Max single todo tool-result payload accepted during history hydration, so a forged
# oversized result is dropped before parsing (AIAgent._hydrate_todo_store).
MAX_TODO_RESULT_CHARS = 512_000
_TRUNCATION_MARKER = "… [truncated]"
# [CN-fork] Caps for the optional `notes` / `code` item fields (same rationale as the content cap).
MAX_TODO_NOTES_CHARS = 16000
MAX_TODO_CODE_CHARS = 16000
# [CN-fork] Maximum number of archived (finished-and-dropped) todos kept in state; oldest dropped first.
MAX_ARCHIVED_TODOS = 500
# [CN-fork] Reminder surfaced as the result "message" once the list is non-empty and every item
# is finished — exact Kimi TodoList wording.
_ALL_DONE_REMINDER = (
    "All todos are done. "
    "Please review the requirements again to ensure nothing is left unfinished."
)
_TERMINAL_STATUSES = {"completed", "cancelled"}
# Persisted as ordinary message content; ContextCompressor keys on this stable header to
# tell the synthetic post-compaction row from a real user message.
TODO_INJECTION_HEADER = "[Your active task list was preserved across context compression]"
# Closes a folded snapshot block (after any skill-reload notice), so stripping a stale block keeps user
# text merged after it (agent/conversation_compression_todo.py).
TODO_INJECTION_FOOTER = "[End of preserved task list]"
_STATUS_MARKERS = {"completed": "[x]", "in_progress": "[>]", "pending": "[ ]", "cancelled": "[~]"}
_ACTIVE_STATUSES = {"pending", "in_progress"}


class TodoStore:
    """In-memory todo list, one per AIAgent. List position is priority; items are
    ``{id, content, status, parent?, notes?, code?}`` — ``parent`` nests a subtask.

    [CN-fork] ``notes`` is free-form detail (kept across merges when omitted); ``code`` is
    verification run when the item is marked completed. Finished items dropped by a replace-mode
    write move to ``_archived`` (bounded by MAX_ARCHIVED_TODOS). Warnings produced by the write
    pipeline accumulate on ``_warnings`` and are surfaced via pop_warnings()."""

    def __init__(self):
        self._items: list[dict[str, str]] = []
        self._archived: list[dict[str, str]] = []
        self._warnings: list[str] = []
        self._conflict_error: Optional[str] = None
        self._revision = 0

    def _fresh_items(self, todos: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Validate, dedupe and order a whole new list (replace / restore)."""
        return self._normalize_order([self._validate(t) for t in self._dedupe_by_id(todos)])

    def write(self, todos: list[dict[str, Any]], merge: bool = False,
              auto_fix: bool = True) -> list[dict[str, str]]:
        """Replace the list (default) or merge by id; returns the full list after writing.
        Raises ValueError (leaving the list untouched) if any item is invalid.

        [CN-fork] ``auto_fix`` (default True): when more than one item is in_progress keep the
        first and mark the extras completed; False leaves the conflict and records it for
        pop_conflict_error(). Warnings accumulate on ``_warnings`` (pop_warnings())."""
        before = self.read()
        self._warnings = []
        self._conflict_error = None
        old_items = [item.copy() for item in self._items]
        old_statuses = {item["id"]: item["status"] for item in old_items}
        incoming = self._dedupe_by_id(todos)
        try:
            if merge:
                self._merge(todos)
            else:
                self._items = self._fresh_items(todos)
        except ValueError:
            self._items = before  # rejected write must not leave a partial list behind
            raise
        # [CN-fork] Non-blocking content guards (warnings only).
        self._warnings.extend(self._detect_fuzzy_warnings(incoming, old_items))
        self._warnings.extend(self._detect_duplicate_contents(incoming))
        if not merge and old_items:
            # Archive terminal items dropped by the replacement: finished work is preserved
            # (bounded), abandoned pending/in_progress items are not.
            kept_ids = {item["id"] for item in self._items}
            self._archived.extend(item for item in old_items
                                  if item["id"] not in kept_ids and item["status"] in _TERMINAL_STATUSES)
        if len(self._archived) > MAX_ARCHIVED_TODOS:
            self._archived = self._archived[-MAX_ARCHIVED_TODOS:]
        self._apply_write_guards(old_statuses, auto_fix)
        self._settle()
        if self._items != before:
            self._revision += 1
        return self.read()

    def _settle(self) -> None:
        """Trim and sanitize the list; shared by write() and restore() so a restored snapshot can't
        carry a dangling parent or cycle that hides its items from format_for_injection."""
        del self._items[MAX_TODO_ITEMS:]  # keep the priority head; replays can't grow unbounded
        self._sanitize_parents(self._items)

    def _apply_write_guards(self, old_statuses: dict[str, str], auto_fix: bool) -> None:
        """[CN-fork] Re-open clamp, completion verification and single-in_progress enforcement."""
        # Terminal items (completed/cancelled) cannot be re-opened.
        for item in self._items:
            old_status = old_statuses.get(item["id"])
            if old_status in _TERMINAL_STATUSES and item["status"] in _ACTIVE_STATUSES:
                item["status"] = old_status
                self._warnings.append(f"Item '{item['id']}' was {old_status} and cannot be "
                                      f"re-opened; clamped back to {old_status}.")
        # Verification gate: an item transitioning TO completed with code runs it; on failure it
        # reverts to pending with the error recorded in notes. Never raises.
        for item in self._items:
            if item.get("code") and item["status"] == "completed" and old_statuses.get(item["id"]) != "completed":
                self._verify_completed_transition(item, self._warnings)
        in_progress_ids = [i["id"] for i in self._items if i["status"] == "in_progress"]
        if len(in_progress_ids) <= 1:
            return
        if not auto_fix:
            self._conflict_error = (
                "Multiple items are in_progress: " + ", ".join(in_progress_ids)
                + ". Only one item may be in_progress at a time; mark the current item completed "
                "before starting another (or set auto_fix=True).")
            return
        for item in self._items:
            if item["status"] == "in_progress" and item["id"] != in_progress_ids[0]:
                item["status"] = "completed"
        self._warnings.append(f"Auto-fixed {len(in_progress_ids) - 1} extra in_progress item(s) "
                              "(only one item may be in_progress).")

    def pop_warnings(self) -> list[str]:
        """[CN-fork] Return and clear warnings accumulated by the last write."""
        warnings, self._warnings = list(self._warnings), []
        return warnings

    def pop_conflict_error(self) -> Optional[str]:
        """[CN-fork] Return and clear the auto_fix=False in_progress conflict error."""
        conflict_error, self._conflict_error = self._conflict_error, None
        return conflict_error

    def _merge(self, todos: list[dict[str, Any]]) -> None:
        """Update existing items only in the fields provided; append new ones (validated)."""
        existing = {item["id"]: item for item in self._items}
        for t in self._dedupe_by_id(todos):
            item_id = str(t.get("id", "")).strip()
            if not item_id:
                continue  # can't merge without an id
            cur = existing.get(item_id)
            if cur is None:
                validated = self._validate(t)
                existing[validated["id"]] = validated
                self._items.append(validated)
                continue
            if t.get("content"):
                cur["content"] = self._cap_content(str(t["content"]).strip())
            if t.get("status") and str(t["status"]).strip().lower() in VALID_STATUSES:
                cur["status"] = str(t["status"]).strip().lower()
            # [CN-fork] notes/code update only when the incoming value is truthy.
            if t.get("notes"):
                cur["notes"] = self._cap_field(str(t["notes"]).strip(), MAX_TODO_NOTES_CHARS)
            if t.get("code"):
                cur["code"] = self._cap_field(str(t["code"]).strip(), MAX_TODO_CODE_CHARS)
            if "parent" in t:
                parent = str(t["parent"] or "").strip()
                if parent:
                    cur["parent"] = parent
                else:
                    cur.pop("parent", None)
        # Rebuild preserving original order for existing items (first occurrence wins).
        rebuilt = {item["id"]: existing.get(item["id"], item) for item in self._items}
        self._items = self._normalize_order(list(rebuilt.values()))

    def read(self) -> list[dict[str, str]]:
        return [item.copy() for item in self._items]

    def has_items(self) -> bool:
        return bool(self._items)

    def snapshot(self) -> dict[str, Any]:
        """Full state clients can reconcile atomically."""
        return {"todos": self.read(), "revision": self._revision}

    def restore(self, todos: list[dict[str, Any]], *, revision: Any = 0) -> list[dict[str, str]]:
        """Restore a trusted snapshot without manufacturing a new revision."""
        self._items = self._fresh_items(todos)
        self._settle()
        try:
            self._revision = max(0, int(revision or 0))
        except (TypeError, ValueError):
            self._revision = 0
        return self.read()

    def format_for_injection(self) -> Optional[str]:
        """Render the list for post-compression injection, or None if nothing active. Only
        pending/in_progress items are injected — finished ones make the model re-do work after
        compression. A parent is kept (with its real status marker) when any descendant is
        active so subtasks keep context."""
        if not self._items:
            return None
        children: dict[str, list[dict[str, str]]] = {}
        for item in self._items:
            if item.get("parent"):
                children.setdefault(item["parent"], []).append(item)

        def render(item: dict[str, str], depth: int, out: list[str]) -> bool:
            kid_lines: list[str] = []
            has_active_kid = False
            for kid in children.get(item["id"], []):
                has_active_kid |= render(kid, depth + 1, kid_lines)
            keep = item["status"] in _ACTIVE_STATUSES or has_active_kid
            if keep:
                marker = _STATUS_MARKERS.get(item["status"], "[?]")
                out.append(f"{'  ' * depth}- {marker} {item['id']}. "
                           f"{item['content']} ({item['status']})")
                out.extend(kid_lines)
            return keep

        lines = [TODO_INJECTION_HEADER]
        for item in self._items:
            if not item.get("parent"):
                render(item, 0, lines)
        return "\n".join(lines) if len(lines) > 1 else None

    @staticmethod
    def _cap_content(content: str) -> str:
        """Truncate to MAX_TODO_CONTENT_CHARS keeping the head (the actionable part) + marker."""
        if len(content) > MAX_TODO_CONTENT_CHARS:
            return content[:MAX_TODO_CONTENT_CHARS - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER
        return content

    @staticmethod
    def _cap_field(value: str, limit: int) -> str:
        """[CN-fork] Truncate an oversized optional field (notes/code) to ``limit`` chars."""
        if len(value) > limit:
            return value[:limit - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER
        return value

    @staticmethod
    def _validate(item: dict[str, Any]) -> dict[str, str]:
        """Normalize one item to ``{id, content, status, parent?}`` (placeholders when missing)."""
        if not isinstance(item, dict):
            return {"id": "?", "content": "(invalid item)", "status": "pending"}
        item_id = str(item.get("id", "")).strip() or "?"
        content = str(item.get("content", "")).strip()
        if not content:
            raise ValueError(
                f"Todo item '{item_id}' has empty or missing content. "
                "Each item must have a non-empty description."
            )
        status = str(item.get("status", "pending")).strip().lower()
        result = {"id": item_id,
                  "content": TodoStore._cap_content(content),
                  "status": status if status in VALID_STATUSES else "pending"}
        for field, cap in (("notes", MAX_TODO_NOTES_CHARS), ("code", MAX_TODO_CODE_CHARS)):  # [CN-fork]
            value = str(item.get(field) or "").strip()
            if value:
                result[field] = TodoStore._cap_field(value, cap)
        parent = str(item.get("parent") or "").strip()
        if parent and parent != item_id:
            result["parent"] = parent
        return result

    @staticmethod
    def _sanitize_parents(items: list[dict[str, str]]) -> None:
        """Drop dangling parent refs and break cycles in place (such items become roots)."""
        by_id = {item["id"]: item for item in items}
        for item in items:
            if item.get("parent") and item["parent"] not in by_id:
                item.pop("parent", None)
        for item in items:
            walked, node = {item["id"]: item}, item
            while node.get("parent"):
                if node["parent"] in walked:
                    # Cut at the node the loop returns to, taken from this walk: ``item``
                    # may hang below the cycle and keeps its link (#156671), and a by_id
                    # lookup can land on a same-id ``?`` placeholder outside the loop.
                    walked[node["parent"]].pop("parent", None)
                    break
                node = by_id[node["parent"]]
                walked[node["id"]] = node

    @staticmethod
    def _dedupe_by_id(todos: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Collapse duplicate ids, keeping the last occurrence in its position."""
        last_index: dict[str, int] = {}
        for i, item in enumerate(todos):  # non-dicts get a synthetic key; _validate handles them
            key = str(item.get("id", "")).strip() if isinstance(item, dict) else f"__invalid_{i}"
            last_index[key or "?"] = i
        return [todos[i] for i in sorted(last_index.values())]

    @staticmethod
    def _normalize_order(items: list[dict[str, str]]) -> list[dict[str, str]]:
        """Lift the in_progress step ahead of any earlier pending placeholder. Nested lists
        keep authored order — reordering would tear a subtask from its siblings."""
        statuses = [item["status"] for item in items]
        if any(item.get("parent") for item in items) or "in_progress" not in statuses:
            return items
        active_index = statuses.index("in_progress")
        if "pending" not in statuses[:active_index]:
            return items
        normalized = items.copy()
        normalized.insert(statuses.index("pending"), normalized.pop(active_index))
        return normalized

    @staticmethod
    def _detect_fuzzy_warnings(todos: list[Any], old_items: list[dict[str, str]]) -> list[str]:
        """[CN-fork] Non-blocking warnings for incoming content that near-matches an existing item
        (token-sort ratio on lowercased strings >= 75; first hit per new item only)."""
        if not old_items:
            return []
        old_contents = [item["content"] for item in old_items]
        old_content_set = set(old_contents)
        warnings: list[str] = []
        for t in todos:
            if not isinstance(t, dict):
                continue
            content = str(t.get("content", "")).strip()
            if not content or content in old_content_set:
                continue
            best = _best_fuzzy_match(content, old_contents)
            if best is not None:
                old = old_items[best]
                warnings.append(f"'{content}' looks like existing '{old['content']}' (id {old['id']})")
        return warnings

    @staticmethod
    def _detect_duplicate_contents(todos: list[Any]) -> list[str]:
        """[CN-fork] Warn when incoming items share content but carry different ids."""
        warnings: list[str] = []
        first_id_by_content: dict[str, str] = {}
        warned: set = set()
        for t in todos:
            if not isinstance(t, dict):
                continue
            content = str(t.get("content", "")).strip()
            if not content:
                continue
            item_id = str(t.get("id", "")).strip() or "?"
            first_id = first_id_by_content.setdefault(content, item_id)
            if first_id != item_id and content not in warned:
                warnings.append(f"Duplicate content across ids {first_id} and {item_id}: '{content}'")
                warned.add(content)
        return warnings

    def _verify_completed_transition(self, item: dict[str, str], warnings: list[str]) -> None:
        """[CN-fork] Run an item's verification code when it is marked completed. On failure the
        item reverts to pending, the error is appended to notes (500 chars) and a warning recorded."""
        try:
            success, output = run_verification_code(item.get("code", ""))
        except Exception as exc:
            success, output = False, str(exc)
        if success:
            return
        item["status"] = "pending"
        note = "[verification failed] " + output[:500]
        existing_notes = item.get("notes", "")
        item["notes"] = existing_notes + "\n" + note if existing_notes else note
        warnings.append(f"Item '{item['id']}' marked completed failed verification and was "
                        f"reverted to pending: {output[:200]}")


def _best_fuzzy_match(content: str, candidates: list[str], cutoff: float = 75.0) -> Optional[int]:
    """[CN-fork] Index of the best token-sort match >= cutoff (rapidfuzz when installed, else difflib)."""
    try:
        import rapidfuzz
        matches = rapidfuzz.process.extract(content, candidates, scorer=rapidfuzz.fuzz.token_sort_ratio,
                                            limit=1, score_cutoff=cutoff, processor=str.lower)
        return matches[0][2] if matches else None
    except ImportError:
        import difflib

        def norm(text: str) -> str:
            return " ".join(sorted(text.lower().split()))
        target, best, best_score = norm(content), None, cutoff
        for index, candidate in enumerate(candidates):
            score = difflib.SequenceMatcher(None, target, norm(candidate)).ratio() * 100
            if score >= best_score:
                best, best_score = index, score
        return best


def _verification_argv(code: str) -> list[str]:
    """[CN-fork] Resolve a non-shell code string to a subprocess argv: existing .py under
    sys.executable, .sh under bash (fallback sh), .ps1 under powershell -File, else inline Python.
    Under the frozen runtime python verification runs in-process (run_verification_code)."""
    lowered = code.lower()
    if lowered.endswith(".py") and os.path.isfile(code):
        return [sys.executable, code]
    if lowered.endswith(".sh") and os.path.isfile(code):
        return [shutil.which("bash") and "bash" or (shutil.which("sh") and "sh") or "bash", code]
    if lowered.endswith(".ps1") and os.path.isfile(code):
        return ["powershell", "-File", code]
    return [sys.executable, "-c", code]


def run_verification_code(code: str, timeout: int = 30) -> tuple[bool, str]:
    """[CN-fork] Run a todo item's verification code synchronously (Kimi TodoList semantics):
    ``!``-prefixed code runs as a shell command; an existing .py/.sh/.ps1 path runs under the
    matching interpreter; anything else runs as inline Python. Returns (success, output) with
    stdout+stderr merged. Empty code is a no-op success. Never raises."""
    stripped = str(code or "").strip()
    if not stripped:
        return True, ""
    try:
        if stripped.startswith("!"):
            command = stripped[1:].strip()
            if not command:
                return True, ""
            # S602 here: [CN-fork] a MODEL-written todo verification command (``!``-prefixed ``code``). It runs
            # without the terminal tool's dangerous-command approval; kept as shipped in cn.3, open for review.
            proc = subprocess.run(command, shell=True, capture_output=True, text=True, encoding="utf-8",  # noqa: S602
                                  errors="replace", stdin=subprocess.DEVNULL, timeout=timeout, check=False)
        else:
            is_py_file = stripped.lower().endswith(".py") and os.path.isfile(stripped)
            # P-063: in the PyInstaller-frozen runtime sys.executable is the Hermes CLI binary;
            # spawning it with a .py path or ``-c`` dies with argparse "invalid choice".
            from tools.runtime_compat import is_frozen_runtime, run_python_script_in_process

            if is_frozen_runtime() and (is_py_file or _verification_argv(stripped)[0] == sys.executable):
                if is_py_file:
                    exit_code, stdout, stderr = run_python_script_in_process(stripped, timeout)
                else:
                    import tempfile
                    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as tf:
                        tf.write(stripped)
                        tmp_path = tf.name
                    try:
                        exit_code, stdout, stderr = run_python_script_in_process(tmp_path, timeout)
                    finally:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                output = stdout or ""
                if stderr:
                    output = (output + "\n" + stderr) if output else stderr
                if exit_code == 0:
                    return True, output
                return False, f"Code failed (exit code {exit_code}):\n{output}"
            proc = subprocess.run(_verification_argv(stripped), capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", stdin=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return False, f"Code execution timed out after {timeout}s."
    except Exception as exc:  # FileNotFoundError / OSError / anything else: report, never raise
        return False, str(exc)
    output = proc.stdout or ""
    if proc.stderr:
        output = (output + "\n" + proc.stderr) if output else proc.stderr
    if proc.returncode == 0:
        return True, output
    return False, f"Code failed (exit code {proc.returncode}):\n{output}"


def todo_tool(todos: Optional[list[dict[str, Any]]] = None, merge: bool = False,
              store: Optional[TodoStore] = None, auto_fix: bool = True) -> str:
    """Write ``todos`` (replace, or ``merge`` by id) or read when None -> list + summary JSON.

    [CN-fork] The result also carries ``warnings`` (non-blocking write feedback), the archived
    count in ``summary`` and the all-done reminder in ``message`` (or null); ``auto_fix=False``
    turns a multi-in_progress write into a hard error."""
    if store is None:
        return tool_error("TodoStore not initialized")
    if todos is None:
        items = store.read()
    else:
        if isinstance(todos, str):  # [CN-fork] models sometimes send the list as a JSON string
            try:
                todos = json.loads(todos)
            except (json.JSONDecodeError, TypeError):
                return tool_error("todos must be a list of objects, got unparseable string")
        if not isinstance(todos, list):
            return tool_error(f"todos must be a list, got {type(todos).__name__}")
        try:
            items = store.write(todos, merge, auto_fix=auto_fix)
        except ValueError as e:
            return tool_error(str(e))
        conflict_error = store.pop_conflict_error()
        if conflict_error is not None:
            return tool_error(conflict_error)
    warnings = store.pop_warnings()
    summary = {"total": len(items)}
    for status in ("pending", "in_progress", "completed", "cancelled"):
        summary[status] = sum(1 for i in items if i["status"] == status)
    summary["archived"] = len(store._archived)
    message = (_ALL_DONE_REMINDER
               if items and all(item["status"] in _TERMINAL_STATUSES for item in items) else None)
    return json.dumps({"todos": items, "revision": store.snapshot()["revision"],
                       "summary": summary, "warnings": warnings, "message": message}, ensure_ascii=False)


def check_todo_requirements() -> bool:
    """Todo tool has no external requirements -- always available."""
    return True


# Behavioral guidance is baked into the (static, cached) description; item shape and merge
# semantics live ONLY in the parameter schema.
TODO_SCHEMA = {
    "name": "todo_list",
    "description": (
        # See #95681.
        "Track a task list for multi-step work (3+ steps). Use for complex tasks "
        "with 3+ steps or when the user provides multiple tasks. "
        "For 'all N items' tasks, enumerate every instance as its own checklist "
        "item so none are silently dropped. "
        "Call with no parameters to read the current list.\n"
        "List order is priority. Only ONE item in_progress at a time. "
        "Break large phases into subtasks via parent. "
        "Mark an item completed only after the work is verified done, never "
        "based on intent. If something fails, cancel it and add a revised "
        "item. Always returns the full current list.\n"
        # [CN-fork] fork-only behaviour (notes/code verification, archive, warnings).
        "Done items cannot be re-opened; replace-dropped done items are archived. Items with "
        "`code` are verified on completion (failure reverts to pending, error in notes). "
        "auto_fix=true (default) auto-completes extra in_progress items; false rejects the "
        "write. Results carry 'warnings' and an all-done reminder in 'message'."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "description": "Task items to write.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string"
                        },
                        "content": {
                            "type": "string",
                            "description": "Task description"
                        },
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "completed", "cancelled"]
                        },
                        "notes": {
                            "type": "string",
                            "description": "Optional notes/details; updated on merge only when provided"
                        },
                        "code": {
                            "type": "string",
                            "description": ("Optional verification: inline Python, .py path, `!`-prefixed "
                                            "shell command, or .sh/.ps1 path. Runs on completion; failure "
                                            "reverts to pending")
                        },
                        "parent": {
                            "type": "string",
                            "description": "Optional id of another item, making this a nested subtask. Omit for top-level."
                        }
                    },
                    "required": ["id", "content", "status"]
                }
            },
            "merge": {
                "type": "boolean",
                "description": (
                    "true: update existing items by id, add new ones. "
                    "false: replace the entire list with a fresh plan."
                ),
                "default": False
            },
            "auto_fix": {
                "type": "boolean",
                "default": True,
                "description": "Auto-complete extra in_progress items (true, default) or error (false)"
            }
        },
        "required": []
    }
}

# Pre-rename names that replay as the Todo tool. tools.calls._LEGACY_TOOL_ALIASES derives its todo
# entries from this, so the alias map and the transcript/TUI predicates below cannot drift.
TODO_LEGACY_ALIASES = ("todo",)
TODO_TOOL_NAMES = frozenset((TODO_SCHEMA["name"], *TODO_LEGACY_ALIASES))


def is_todo_tool_name(name: Any) -> bool:
    """True for the Todo tool's current name or a legacy alias (an already-unwrapped dispatch name)."""
    return isinstance(name, str) and name in TODO_TOOL_NAMES


def is_todo_tool_call(tool_call: Any) -> bool:
    """True when a transcript tool_call entry (dict or object) invoked the Todo tool.

    Covers the current name, legacy aliases, and the ``tool_call`` bridge (``todo_list`` is deferred by
    default, and the transcript keeps the bridge name). The bridge is peeled from the recorded arguments
    only, never live tool-search config, and must wrap exactly one call. Keep this module free of model_tools / agent.tool_executor
    imports: TUI resume and run_agent call this without loading either.
    """
    from session_rules.turns import _tc_field

    fn = _tc_field(tool_call, "function")
    name, raw_args = _tc_field(fn, "name") or "", _tc_field(fn, "arguments")
    if is_todo_tool_name(name):
        return True
    # Cheap heuristic before the bridge modules load: skip args without a literal "todo". Only a
    # unicode-escaped name slips past, which json.dumps never writes for ASCII.
    if isinstance(raw_args, str) and "todo" not in raw_args:
        return False
    from tools.tool_search_catalog import TOOL_CALL_NAME

    if name != TOOL_CALL_NAME:
        return False
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except json.JSONDecodeError:
        return False
    if not isinstance(args, dict):
        return False
    from tools.deferral import normalize_tool_call_entries

    entries, error = normalize_tool_call_entries(args)
    return not error and len(entries) == 1 and is_todo_tool_name(entries[0]["name"])


from tools.registry import registry, tool_error

registry.register(
    name="todo_list", toolset="todo", schema=TODO_SCHEMA, check_fn=check_todo_requirements,
    handler=lambda args, **kw: todo_tool(
        todos=args.get("todos"), merge=args.get("merge", False), store=kw.get("store"),
        auto_fix=args.get("auto_fix", True)),
    emoji="📋")
