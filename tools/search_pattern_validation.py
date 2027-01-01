"""Preflight validation for ``search_files`` content patterns.

``search_files`` content search passes the pattern to ripgrep/grep as a REGULAR EXPRESSION.
Models frequently pass a file glob (``**/*``, ``*.py``, ``src/**``) or an unescaped regex
metacharacter (``return {|...``) instead; the engine then fails with a raw Rust-regex error
("regex parse error: repetition operator missing expression"). This module turns those failures
into one actionable message before any engine runs, and translates any engine regex-parse
failure that slips through into the same guidance.

The ENGINE is the syntax oracle, not Python's ``re``: dialect differences are real
(``\\p{Han}`` unicode properties, ``(?<name>...)`` named groups and POSIX classes such as
``[[:alpha:]]`` are valid ripgrep patterns that ``re.compile`` rejects). Preflight therefore
only rejects what is unambiguous without a regex engine — obvious file globs and an unescaped
``{`` that starts no quantifier — and leaves the rest to the engine, whose failure is
translated by :func:`engine_regex_error_message`.

Pure string logic (stdlib ``re`` for the static shapes only); no file I/O.
"""

from __future__ import annotations

import re
from typing import Optional

_GLOB_STAR_EXT_RE = re.compile(r"^(?:[A-Za-z0-9_.\-]+/)*\*\.[A-Za-z0-9_+-]+$")
_GLOB_DIR_STAR_RE = re.compile(r"^(?:[A-Za-z0-9_.\-]+/)*\*$")
_QUANTIFIER_RE = re.compile(r"\{\d+(?:,\d*)?\}")
# Escapes whose brace group belongs to the escape itself (``\p{Han}``, ``\x{1F600}``,
# ``\N{...}``, ``\o{...}``, ``\g{...}``): their ``{`` starts no repetition quantifier.
_BRACE_ESCAPE_LETTERS = frozenset("pPxXuNgo")
_ENGINE_REGEX_ERROR_MARKERS = (
    "regex parse error",
    "repetition operator missing expression",
    "repetition quantifier expects a valid decimal",
    "unclosed character class",
    "unclosed group",
    "unrecognized escape sequence",
)

_GUIDANCE = (
    "The pattern is a regular expression. Escape literal regex metacharacters "
    "(* + ? ( ) [ ] { } | . ^ $ \\) with a backslash; to filter files by a glob use "
    "file_glob (e.g. file_glob='*.py'), and to find files by name use target='files'."
)


def _looks_like_glob(pattern: str) -> bool:
    """True for an obvious file glob passed where a content regex belongs."""
    p = pattern.strip()
    if not p or ("*" not in p):
        return False
    if any(ch in p for ch in "|()[]^$\\+"):
        return False
    if p in {"*", "**", "**/*", "*/*", "**/**"}:
        return True
    if p.startswith("**/") or "/**" in p or p.endswith("/**"):
        return True
    if _GLOB_STAR_EXT_RE.match(p):
        return True
    if _GLOB_DIR_STAR_RE.match(p) and "/" in p:
        return True
    # Brace globs: *.{js,ts}, src/*.{js,tsx}
    if "{" in p and "}" in p and "," in p and re.fullmatch(
        r"(?:[A-Za-z0-9_.\-]+/)*\*\.[A-Za-z0-9_+-]+(?:,[A-Za-z0-9_+-]+)+", p.replace("{", "").replace("}", "")
    ):
        return True
    return False


def _invalid_brace_index(pattern: str) -> Optional[int]:
    """Index of the first unescaped ``{`` outside a character class that starts no
    valid ``{n}``/``{n,}``/``{n,m}`` quantifier.

    A POSIX class (``[:alpha:]``), collating symbol (``[.ch.]``) or equivalence class
    (``[=a=]``) inside a bracket expression is skipped as a unit, so the ``]`` closing
    ``[:alpha:]`` does not end the outer class: ``[[:alpha:]{}]`` is one class and its
    braces are literals, not a quantifier.  The brace group of an escape that owns one
    (``\\p{Han}``, ``\\x{1F600}``) is skipped as a unit too.
    """
    i = 0
    in_class = False
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            nxt = pattern[i + 1] if i + 1 < n else ""
            if nxt in _BRACE_ESCAPE_LETTERS and i + 2 < n and pattern[i + 2] == "{":
                close = pattern.find("}", i + 3)
                i = close + 1 if close != -1 else n
                continue
            i += 2
            continue
        if in_class:
            if ch == "[" and i + 1 < n and pattern[i + 1] in ":.=":
                close = pattern.find(pattern[i + 1] + "]", i + 2)
                i = close + 2 if close != -1 else n
                continue
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            continue
        if ch == "{":
            if _QUANTIFIER_RE.match(pattern, i) is None:
                return i
        i += 1
    return None


def content_pattern_problem(pattern: str) -> Optional[str]:
    """Return an actionable error for a glob-like content pattern or an unescaped brace.

    Anything that could be a valid engine regex (including dialect constructs Python's
    ``re`` rejects) returns ``None`` and reaches ripgrep/grep, whose parse error is
    translated by :func:`engine_regex_error_message`.
    """
    if not isinstance(pattern, str) or not pattern or pattern.isspace():
        return None
    if _looks_like_glob(pattern):
        p = pattern.strip()
        glob_example = p if (p.startswith("*.") and "{" not in p) else "*.py"
        return (
            f"search_files content pattern is a regular expression; '{p}' looks like a file glob. "
            f"For a content search keep a regex and filter paths with file_glob (e.g. file_glob='{glob_example}'); "
            f"to find files by glob use target='files' with pattern='{p}'."
        )
    brace = _invalid_brace_index(pattern)
    if brace is not None:
        return (
            f"search_files content pattern is a regular expression: the unescaped '{{' at position "
            f"{brace} does not start a valid quantifier ({{n}}, {{n,}}, {{n,m}}). "
            f"Escape it as '\\{{' to match a literal brace. {_GUIDANCE}"
        )
    return None


def engine_regex_error_message(error_message: str) -> Optional[str]:
    """Translate a raw engine regex-parse error into the same actionable guidance, else ``None``."""
    lowered = str(error_message or "").lower()
    if not any(marker in lowered for marker in _ENGINE_REGEX_ERROR_MARKERS):
        return None
    return f"invalid regular expression. {_GUIDANCE}"


__all__ = ["content_pattern_problem", "engine_regex_error_message"]
