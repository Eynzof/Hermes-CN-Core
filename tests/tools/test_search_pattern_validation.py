"""search_files content patterns: globs / bare braces get actionable errors, not raw rg errors.

The search engine (ripgrep/grep) is the syntax oracle, not Python's ``re``: dialect
constructs such as ``\\p{Han}``, ``(?<name>...)`` and POSIX classes pass preflight and
reach the engine, whose parse errors are translated into the same guidance.
"""

from __future__ import annotations

import json
import warnings

import pytest

from tools.search_pattern_validation import content_pattern_problem, engine_regex_error_message

_BARE_BRACE = "alpha {|beta|gamma"


@pytest.mark.parametrize("pattern", ["**/*", "*.py", "*.js", "src/**", "src/**/*.ts", "**/*.md", "src/*.py", "*.{js,ts}"])
def test_glob_like_content_patterns_are_redirected(pattern: str) -> None:
    message = content_pattern_problem(pattern)
    assert message and "regular expression" in message, pattern
    assert "file_glob" in message and "target='files'" in message


@pytest.mark.parametrize("pattern", [_BARE_BRACE, "foo{bar", "a{"])
def test_bare_or_invalid_brace_patterns_get_escaped_guidance(pattern: str) -> None:
    message = content_pattern_problem(pattern)
    assert message and "Escape it as" in message, pattern
    assert "regex parse error" not in message


@pytest.mark.parametrize("pattern", [
    r"\p{Han}", r"\p{L}+", "(?<name>abc)", "[[:alpha:]{}]", "[[:digit:]]+", "[.ch.]{2}",
    "[unclosed", "(?P<bad", "*bad",
])
def test_patterns_valid_for_the_engine_pass_preflight(pattern: str) -> None:
    """Dialect constructs Python's re rejects (and engine errors) reach the engine untouched."""
    assert content_pattern_problem(pattern) is None, pattern


@pytest.mark.parametrize("pattern", [
    "def main", "return \\{", "a{2,3}", "[{]x", "foo\\{bar", ".*", "TODO|FIXME",
    "return True\\n\\ndef teardown", "https?://example\\.com",
])
def test_valid_regexes_pass_preflight(pattern: str) -> None:
    assert content_pattern_problem(pattern) is None, pattern


def test_preflight_emits_no_regular_expression_future_warning() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert content_pattern_problem("[[:alpha:]]") is None
    assert [w for w in caught if issubclass(w.category, FutureWarning)] == []


@pytest.mark.parametrize("raw", [
    "rg: regex parse error:\n    (**/*)\n       ^\nerror: repetition operator missing expression",
    "rg: regex parse error:\n    ([unclosed)\n     ^\nerror: unclosed character class",
    "rg: regex parse error:\n    (a(b)\n       ^\nerror: unclosed group",
])
def test_raw_engine_regex_errors_are_translated_without_rg_text(raw: str) -> None:
    translated = engine_regex_error_message(raw)
    assert translated and "invalid regular expression" in translated
    assert "regex parse error" not in translated
    assert "file_glob" in translated


def test_non_regex_engine_errors_are_not_translated() -> None:
    assert engine_regex_error_message("rg: permission denied") is None


def test_search_tool_rejects_glob_and_invalid_brace_before_running_an_engine(monkeypatch) -> None:
    """End-to-end through search_tool: no file-ops search call, structured actionable error."""
    from tools import file_tools

    called = []

    class _Ops:
        def search(self, **kwargs):  # pragma: no cover - must not be reached
            called.append(kwargs)
            raise AssertionError("search should not run for an invalid content pattern")

    monkeypatch.setattr(file_tools, "_get_file_ops", lambda task_id: _Ops())
    for pattern, needle in (("**/*", "looks like a file glob"), ("*.js", "looks like a file glob"),
                            (_BARE_BRACE, "does not start a valid quantifier")):
        payload = json.loads(file_tools.search_tool(pattern, path=".", task_id="pattern-test"))
        assert needle in payload["error"], payload
        assert "regex parse error" not in payload["error"]
    assert called == []


def test_search_tool_still_accepts_target_files_with_glob_pattern(monkeypatch) -> None:
    from tools import file_tools

    class _Ops:
        def search(self, **kwargs):
            from tools.file_operations import SearchResult
            return SearchResult(files=["a.py"], total_count=1)

    monkeypatch.setattr(file_tools, "_get_file_ops", lambda task_id: _Ops())
    payload = json.loads(file_tools.search_tool("*.py", target="files", path=".", task_id="files-glob"))
    assert "error" not in payload, payload
    assert payload.get("files") == ["a.py"]
