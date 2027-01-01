"""Behavior contracts for the module-level default-session helpers (kimi-style scripting API)."""

from __future__ import annotations

import pytest

from hermes_agent_sdk import (
    cancel_prompt,
    clear_context,
    clear_default_context,
    close_session,
    compact_context,
    compact_default_context,
    create_session,
    get_default_session,
    print_usage,
    prompt,
)
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, write_hermes_home


def _fast(**options):
    options.setdefault("skip_memory", True)
    options.setdefault("skip_context_files", True)
    return options


def test_prompt_lazily_creates_and_reuses_one_default_session(sdk_home):
    with FakeLLMServer([Text("a1"), Text("a2")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        assert get_default_session() is None
        assert prompt("first") == "a1"
        session = get_default_session()
        assert session is not None
        assert prompt("second") == "a2"
        assert get_default_session() is session
        assert len(session.history) == 4
        # the second request carries the first exchange (same conversation context)
        user_texts = [
            m.get("content") for m in srv.main_requests()[1]["messages"] if m.get("role") == "user"
        ]
        assert user_texts == ["first", "second"]


def test_create_session_is_independent_of_the_default_session(sdk_home):
    with FakeLLMServer([Text("explicit")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with create_session(**_fast()) as session:
            assert prompt("hello", session=session) == "explicit"
            assert get_default_session() is None
            assert len(session.history) == 2


def test_clear_default_context_drops_history_and_rotates_id(sdk_home):
    with FakeLLMServer([Text("old"), Text("new")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        assert prompt("old question") == "old"
        old_id = get_default_session().id
        clear_default_context()
        session = get_default_session()
        assert session is not None
        assert session.history == []
        assert session.id != old_id
        assert prompt("new question") == "new"
        user_texts = [
            m.get("content") for m in srv.main_requests()[-1]["messages"] if m.get("role") == "user"
        ]
        assert user_texts == ["new question"]


def test_clear_default_context_without_a_session_creates_a_fresh_one():
    close_session()
    assert get_default_session() is None
    clear_default_context()
    session = get_default_session()
    assert session is not None and session.history == [] and session.closed is False


def test_compact_default_context_previews_and_noops_without_session(sdk_home):
    close_session()
    assert compact_default_context() is None
    with FakeLLMServer([Text("one"), Text("two")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        prompt("q1")
        prompt("q2")
        result = compact_default_context(preview=True)
        assert result is not None and result.status == "preview"
        assert len(get_default_session().history) == 4


def test_close_session_releases_default_and_next_prompt_starts_fresh(sdk_home):
    with FakeLLMServer([Text("one"), Text("two")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        prompt("first")
        old = get_default_session()
        old_id = old.id
        close_session()
        assert old.closed is True
        assert get_default_session() is None
        assert cancel_prompt() is False
        assert prompt("second") == "two"
        assert get_default_session().id != old_id
        user_texts = [
            m.get("content") for m in srv.main_requests()[-1]["messages"] if m.get("role") == "user"
        ]
        assert user_texts == ["second"]


def test_context_aliases_accept_an_explicit_session(sdk_home):
    with FakeLLMServer([Text("one")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with create_session(**_fast()) as session:
            prompt("hello", session=session)
            assert len(session.history) == 2
            clear_context(session)
            assert session.history == []
            assert compact_context(session) is None


def test_print_usage_reports_counts_and_handles_no_session(sdk_home, capsys):
    close_session()
    print_usage()
    assert "No active session." in capsys.readouterr().out
    with FakeLLMServer([Text("hi")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        prompt("hello")
        print_usage()
        out = capsys.readouterr().out
        assert "Session " in out and "requests=1" in out and "tokens=" in out and "context=" in out
