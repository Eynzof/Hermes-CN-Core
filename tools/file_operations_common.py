"""Result dataclasses and pure text helpers shared by ``tools.file_operations``
and its search/lint mixins. Leaf module (imports nothing from ``tools`` at module
scope) so nothing cycles. The ``to_dict`` output of every class here IS tool
behavior — key names, order and omission rules are pinned by tests and read by
the model.
"""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, ClassVar, Dict, List, Optional, Tuple


@dataclass
class ReadResult:
    """Result from reading a file."""
    content: str = ""
    total_lines: int = 0
    file_size: int = 0
    truncated: bool = False
    truncated_lines: Optional[bool] = None
    hint: Optional[str] = None
    is_binary: bool = False
    is_image: bool = False
    base64_content: Optional[str] = None
    mime_type: Optional[str] = None
    dimensions: Optional[str] = None  # For images: "WIDTHxHEIGHT"
    error: Optional[str] = None
    #: True only when the path is genuinely absent. An error with this False is a read that
    #: FAILED (transport down, no byte transport installed); callers deciding whether a path
    #: is free must not read that as "absent". See patch_parser._apply_add.
    not_found: bool = False
    similar_files: list[str] = field(default_factory=list)
    _snapshot: Optional[tuple] = None
    # sha256 of the exact on-disk bytes ``read_file_raw`` decoded (BOM included).
    _content_sha256: Optional[str] = None
    # read_file_raw refused the file for exceeding its size cap: it exists, but no content came back.
    _too_large: bool = False

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_") and v is not None and v != []}


@dataclass
class WriteResult:
    """Result from writing a file."""
    bytes_written: int = 0
    dirs_created: bool = False
    # True when the on-disk sha256 matched the intended content; None when the
    # backend couldn't verify (no sha256sum). A mismatch is a hard error, never a flag.
    verified: Optional[bool] = None
    _content_sha256: Optional[str] = None
    lint: Optional[dict[str, Any]] = None
    # LSP semantic diagnostics, kept separate from ``lint`` (syntax) so the model
    # reads the two as independent signals. None when LSP is off/inapplicable.
    lsp_diagnostics: Optional[str] = None
    error: Optional[str] = None
    warning: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_") and v is not None}


@dataclass
class PatchResult:
    """Result from patching a file."""
    success: bool = False
    diff: str = ""
    # Compact changed line-range summary, e.g. "L42-L58 (+4/-2)" (see summarize_unified_diff).
    changed_lines: Optional[str] = None
    files_modified: list[str] = field(default_factory=list)
    files_created: list[str] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)
    lint: Optional[dict[str, Any]] = None
    lsp_diagnostics: Optional[str] = None  # see WriteResult.lsp_diagnostics
    error: Optional[str] = None
    # Success-shaped no-op: the edit was already present, nothing written; ``note`` says why.
    no_change: bool = False
    note: Optional[str] = None
    # One ``(path, read_sha256, written_sha256)`` per file write, in order: the sha256 of the
    # bytes the edit read ("" when it created the file, None when unknown) and of the bytes it
    # wrote (None when unknown). patch_tool carries a task's full-file baseline across them.
    _writes: list[tuple[str, Optional[str], Optional[str]]] = field(default_factory=list)

    # Emission order is part of the output contract.
    _DICT_FIELDS: ClassVar[tuple] = (
        "diff", "changed_lines", "files_modified", "files_created", "files_deleted",
        "lint", "lsp_diagnostics", "error",
    )

    def to_dict(self) -> dict:
        result: dict[str, Any] = {"success": self.success}
        if self.no_change:
            result["no_change"] = True
        if self.note:
            result["note"] = self.note
        for key in self._DICT_FIELDS:
            value = getattr(self, key)
            if value:
                result[key] = value
        return result


@dataclass
class SearchMatch:
    """A single search match."""
    path: str
    line_number: int
    content: str
    mtime: float = 0.0  # Modification time for sorting


@dataclass
class SearchResult:
    """Result from searching."""
    matches: list[SearchMatch] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    total_count: int = 0
    truncated: bool = False
    limit_reason: Optional[str] = None
    warning: Optional[str] = None
    error: Optional[str] = None
    # Unreadable paths behind the "Skipped N unreadable path(s)" sentence in ``warning``,
    # plus the diagnostics dropped past the runner's cap: a multi-root merge recomposes
    # one sentence from this data instead of parsing the text. Never serialized.
    skipped_paths: list[str] = field(default_factory=list)
    skipped_omitted: int = 0

    # Below this many matches the verbose array is already compact enough that
    # a path-grouping header would cost more tokens than it saves.
    _DENSIFY_MIN_MATCHES: ClassVar[int] = 5

    def _densify_matches(self) -> Optional[str]:
        """Lossless path-grouped text block: path once, then ``  <line>: <content>``
        rows. Relies on rg/grep emitting a file's hits consecutively. None when
        too few matches to be worth it."""
        if len(self.matches) < self._DENSIFY_MIN_MATCHES:
            return None
        lines: list[str] = []
        current_path: Optional[str] = None
        for m in self.matches:
            if m.path != current_path:
                lines.append(m.path)
                current_path = m.path
            # rstrip only: leading indentation is meaningful code and kept verbatim.
            lines.append(f"  {m.line_number}: {m.content.rstrip()}")
        return "\n".join(lines)

    def to_dict(self, densify: bool = False) -> dict:
        result: dict[str, object] = {"total_count": self.total_count}
        if self.matches:
            dense = self._densify_matches() if densify else None
            if dense is not None:
                # Self-describing so the model never guesses the block's shape.
                result["matches_format"] = (
                    "path-grouped: each file path on its own line, followed by "
                    "indented '<line>: <content>' rows for matches in that file"
                )
                result["matches_text"] = dense
            else:
                result["matches"] = [
                    {"path": m.path, "line": m.line_number, "content": m.content} for m in self.matches
                ]
        if self.files:
            result["files"] = self.files
        if self.counts:
            result["counts"] = self.counts
        if self.truncated:
            result["truncated"] = True
            result["total_count_is_lower_bound"] = True
        for key in ("limit_reason", "warning", "error"):
            value = getattr(self, key)
            if value:
                result[key] = value
        return result


@dataclass
class LintResult:
    """Result from linting a file."""
    success: bool = True
    skipped: bool = False
    output: str = ""
    message: str = ""

    def to_dict(self) -> dict:
        if self.skipped:
            return {"status": "skipped", "message": self.message}
        result = {"status": "ok" if self.success else "error", "output": self.output}
        if self.message:
            result["message"] = self.message
        return result


@dataclass
class ExecuteResult:
    """Result from executing a shell command."""
    stdout: str = ""
    exit_code: int = 0
    # Set when the backend's own ``builtin cd -- <cwd> || exit 126`` wrapper failed:
    # the command never ran, so the verdict is about the working directory, not
    # the requested path (callers must neither cache it nor blame the path).
    cwd_error: str = ""


# ---------------------------------------------------------------------------
# Pure text helpers (no I/O)
# ---------------------------------------------------------------------------

_OSC_SEQUENCE_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_FENCE_MARKER_RE = re.compile(r"'?\x07?__HERMES_FENCE_[A-Za-z0-9]+__\x07?'?")


_CONFLICT_OPEN = re.compile(r"^\s*\d+\|<<<<<<< ", re.MULTILINE)
_CONFLICT_CLOSE = re.compile(r"^\s*\d+\|>>>>>>> ", re.MULTILINE)


def count_conflict_blocks(formatted_content: str) -> int:
    """Unresolved git merge-conflict blocks in a ``LINE|CONTENT`` read; 0 when the page has no
    balanced ``<<<<<<< `` / ``>>>>>>> `` pair (a lone marker in prose or a test fixture is not a
    conflict). Reported on read so the model resolves the conflict instead of editing around it."""
    opens = len(_CONFLICT_OPEN.findall(formatted_content))
    return min(opens, len(_CONFLICT_CLOSE.findall(formatted_content))) if opens else 0


def _strip_terminal_fence_leaks(text: str) -> str:
    """Strip leaked terminal fence wrappers (OSC sequences, fence markers) from
    command output; drops lines that were nothing but wrapper."""
    if not text:
        return text
    cleaned_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        had_terminal_wrapper = "__HERMES_FENCE_" in line or "\x1b]" in line
        cleaned = _FENCE_MARKER_RE.sub("", _OSC_SEQUENCE_RE.sub("", line)).replace("\x07", "")
        if had_terminal_wrapper and cleaned.strip("'\r\n\t ") == "":
            continue
        cleaned_lines.append(cleaned)
    return "".join(cleaned_lines)


_CONFUSABLE_QUOTES = str.maketrans({"\u2019": "'", "\u2018": "'"})  # Finder's curly apostrophes


def filename_match_key(name: str) -> str:
    """Spelling of a file name with its invisible variants collapsed: NFC, every Unicode space
    (``Zs``: macOS puts U+202F before AM/PM in screenshot names) as U+0020, curly single quotes
    as ``'``. Two names with the same key render identically, so a model retyping one can never
    see that it typed the other; read_file and the media resolver both retry on it."""
    import unicodedata
    out = unicodedata.normalize("NFC", name).translate(_CONFUSABLE_QUOTES)
    return "".join(" " if unicodedata.category(ch) == "Zs" else ch for ch in out)


def _detect_line_ending(sample: str) -> Optional[str]:
    """Dominant line ending of ``sample`` (``\\r\\n`` if any CRLF in the first 4KB,
    else ``\\n``), or None for empty/single-line content. Preserves a file's
    endings across write_file/patch: bare-LF tool args would otherwise silently
    normalize CRLF files, and patch would produce mixed endings."""
    head = sample[:4096] if sample else ""
    if "\r\n" in head:
        return "\r\n"
    if "\n" in head:
        return "\n"
    return None


def _normalize_line_endings(text: str, target: str) -> str:
    """Convert every line ending (CRLF, lone CR, LF) in ``text`` to ``target``.
    Idempotent. Collapses to LF first — separate replacements would
    double-convert CRLF → LFLF."""
    lf_normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if target == "\n":
        return lf_normalized
    if target == "\r\n":
        return lf_normalized.replace("\n", "\r\n")
    return text


def prepare_line_ending_match(content: str, old_string: str,
                              new_string: str) -> tuple[str, str, Optional[str]]:
    """The text a patch matches on, its new text, and the file's own line ending.

    Models send bare-LF old/new strings (read_file shows the CR stripped), so on a CRLF
    file an exact anchor could only ever match through a similarity strategy — which
    picks the wrong span. Match on LF-normalized text and put the file's own ending back
    on the result; a CR-bearing old_string is the caller being explicit and keeps its
    bytes."""
    file_ending = _detect_line_ending(content)
    if file_ending == "\r\n" and "\r" not in old_string:
        return content.replace("\r\n", "\n"), new_string.replace("\r\n", "\n"), file_ending
    return content, new_string, file_ending


# UTF-8 BOM (EF BB BF == U+FEFF), prepended by some Windows editors. Stripped on
# read so the model never sees a phantom first character (and patch's first-line
# match works), restored on write when the on-disk file had one.
_UTF8_BOM = "\ufeff"


def _strip_bom(text: str) -> tuple[str, bool]:
    """Return (text-without-leading-BOM, had_bom). Only a leading BOM is
    stripped; mid-content U+FEFF is legitimate data."""
    if _has_bom(text):
        return text[len(_UTF8_BOM):], True
    return text, False


def _has_bom(text: Optional[str]) -> bool:
    """True if ``text`` begins with a UTF-8 BOM."""
    return bool(text) and text.startswith(_UTF8_BOM)


# ---------------------------------------------------------------------------
# Pagination clamps
# ---------------------------------------------------------------------------

DEFAULT_READ_OFFSET = 1
# Default slice for a bare read_file(path): enough for a function/file head without
# pulling 2,000 lines (~100K chars). Callers can still ask limit=2000 (schema maximum).
DEFAULT_READ_LIMIT = 400
DEFAULT_SEARCH_OFFSET = 0
DEFAULT_SEARCH_LIMIT = 50
# Hard cap on search_files context lines (a context=25/40 query exploded to 7,000+ chars).
MAX_SEARCH_CONTEXT = 5

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def summarize_unified_diff(
    diff: str, *, max_context_lines: int = 2, max_chars: int = 400,
) -> tuple[str, str]:
    """Compact (changed-line summary, bounded boundary snippet) for a unified diff.

    Summary example: ``"L42-L58 (+4/-2), L120-L125 (+1/-1)"``. The snippet carries each
    hunk header, its changed lines and up to *max_context_lines* boundary context lines,
    capped at *max_chars*. Pure string work — no I/O, never raises on malformed input."""
    if not diff:
        return "", ""
    lines = diff.splitlines()
    summaries: list[str] = []
    snippet_lines: list[str] = []
    i = 0
    while i < len(lines):
        m = _HUNK_HEADER_RE.match(lines[i])
        if not m:
            i += 1
            continue
        new_start = int(m.group(3))
        new_count = int(m.group(4) or 1)
        j = i + 1
        added = removed = 0
        body: list[str] = []
        while j < len(lines) and not lines[j].startswith(("@@ ", "--- ", "+++ ", "diff --git ")):
            ln = lines[j]
            if ln.startswith("+"):
                added += 1
            elif ln.startswith("-"):
                removed += 1
            body.append(ln)
            j += 1
        rng = f"L{new_start}" if new_count <= 1 else f"L{new_start}-L{new_start + new_count - 1}"
        summaries.append(f"{rng} (+{added}/-{removed})")
        if sum(len(s) + 1 for s in snippet_lines) < max_chars:
            leading: list[str] = []
            for ln in body[:max_context_lines]:
                if not ln.startswith(" "):
                    break
                leading.append(ln)
            trailing: list[str] = []
            for ln in reversed(body[len(leading):][-max_context_lines:]):
                if not ln.startswith(" "):
                    break
                trailing.append(ln)
            snippet_lines.append(lines[i])
            snippet_lines.extend(leading)
            snippet_lines.extend(ln for ln in body if ln.startswith(("+", "-")))
            snippet_lines.extend(reversed(trailing))
        i = j
    snippet = "\n".join(snippet_lines)
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars].rstrip() + "…"
    return ", ".join(summaries), snippet


def _coerce_int(value: Any, default: int) -> int:
    """Best-effort integer coercion for tool pagination inputs."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_read_pagination(offset: Any = DEFAULT_READ_OFFSET,
                              limit: Any = DEFAULT_READ_LIMIT) -> tuple[int, int]:
    """Clamp read_file pagination so invalid values can never reach a sed range
    like ``0,-1p`` (schemas declare bounds, but not every caller enforces them).
    The ``limit`` ceiling is ``tool_output.max_lines`` from config.yaml."""
    from tools.tool_output_limits import get_max_lines
    normalized_offset = max(1, _coerce_int(offset, DEFAULT_READ_OFFSET))
    normalized_limit = max(1, min(_coerce_int(limit, DEFAULT_READ_LIMIT), get_max_lines()))
    return normalized_offset, normalized_limit


def normalize_search_pagination(offset: Any = DEFAULT_SEARCH_OFFSET,
                                limit: Any = DEFAULT_SEARCH_LIMIT) -> tuple[int, int]:
    """Return safe search pagination bounds for shell head/tail pipelines."""
    return max(0, _coerce_int(offset, DEFAULT_SEARCH_OFFSET)), max(1, _coerce_int(limit, DEFAULT_SEARCH_LIMIT))


def _lcs_line_endings(orig_parts: list[str], norm_parts: list[str], new_parts: list[str],
                      default_crlf: bool) -> str:
    """Splice new line content onto original per-line terminators (CRLF iff element ends with ``\\r``)."""
    out: list[str] = []
    prev_crlf = default_crlf
    last_idx = len(new_parts) - 1
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, norm_parts, new_parts, autojunk=False).get_opcodes():
        if tag == "equal":
            out.extend(orig_parts[i1:i2])
            if i2 > i1:
                prev_crlf = orig_parts[i2 - 1].endswith("\r")
            continue
        for k in range(j1, j2):
            text = new_parts[k]
            if k == last_idx:
                out.append(text)  # trailing element after last '\n' carries no terminator
                continue
            if tag == "replace" and (k - j1) < (i2 - i1):
                crlf = orig_parts[i1 + (k - j1)].endswith("\r")
            else:
                crlf = prev_crlf
            crlf = crlf and not text.endswith("\r")
            out.append(text + ("\r" if crlf else ""))
            prev_crlf = crlf
    return "\n".join(out)


def restore_mixed_line_endings(original: str, match_content: str, new_content: str,
                               default_ending: str = "\r\n") -> str:
    """Keep unchanged lines' exact CRLF or LF endings in a mixed-ending file; give
    edited/inserted lines the aligned original line's ending (else previous/default)."""
    norm_parts = match_content.split("\n")
    new_parts = new_content.split("\n")
    orig_parts = original.split("\n")
    if len(orig_parts) != len(norm_parts) or len(orig_parts) > 50_000:
        return _normalize_line_endings(new_content, default_ending)
    return _lcs_line_endings(orig_parts, norm_parts, new_parts, default_ending == "\r\n")


def patch_new_content_endings(original: str, match_content: str, new_content: str,
                              old_string: str, file_ending: Optional[str]) -> str:
    """Line endings for a completed patch_replace: pure CRLF normalized fast path, mixed LCS restore."""
    if not file_ending:
        return new_content
    if file_ending == "\r\n" and "\r" not in old_string:
        if "\n" in original.replace("\r\n", ""):
            return restore_mixed_line_endings(original, match_content, new_content, file_ending)
        return _normalize_line_endings(new_content, file_ending)
    return _normalize_line_endings(new_content, file_ending)
