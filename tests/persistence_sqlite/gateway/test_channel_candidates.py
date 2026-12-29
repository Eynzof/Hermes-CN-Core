"""Browsing IM targets must work with no permission to read system prompts."""

import sqlite3

from persistence.conversation.sessions import NewSession


def test_channel_browse_never_reads_prompt_columns_or_blobs(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(
        "channel", "telegram", chat_id="1", display_name="Team", session_key="agent:main:telegram:dm:1",
        system_prompt="do not load", origin={"chat_id": "1", "chat_name": "Team"},
    ))

    def deny_prompt_reads(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and (
            table == "system_prompts" or (table == "sessions" and column in {"system_prompt", "system_prompt_hash"})
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with store.holder()._read_ctx() as conn:
        conn.set_authorizer(deny_prompt_reads)
        try:
            row, = store.routing.list_channel_sessions(platform="telegram", limit=1)
        finally:
            conn.set_authorizer(None)
    assert row.chat_id == "1" and row.display_name == "Team"
