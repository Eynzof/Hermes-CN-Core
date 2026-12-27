"""Parity contract for ``MessageRepository.merge_message_display_metadata`` and timeline checkpoint binding."""
from __future__ import annotations

from persistence.conversation.messages import NewMessage
from persistence.core.identity import MessageId, SessionId
from persistence.conversation.sessions import NewSession


def test_merge_message_display_metadata_preserves_content_api_content_and_siblings(backend, scope_a):
    store = backend.open(scope_a)
    sid = SessionId("meta-merge-s1")
    other = SessionId("meta-merge-s2")
    store.sessions.create(NewSession(session_id=sid, source="desktop"))
    store.sessions.create(NewSession(session_id=other, source="desktop"))

    user_id = store.messages.append(
        sid,
        NewMessage(
            role="user",
            content="edit file",
            api_content="edit file\n\n<memory>ctx</memory>",
            display_metadata={"typed_ask": "edit file"},
            timestamp=10.0,
        ),
    )
    reply_id = store.messages.append(sid, NewMessage(role="assistant", content="done", timestamp=11.0))

    cp = {"hash": "a" * 40, "cwd": "/work/proj", "taken_at": 10.5}
    assert store.messages.merge_message_display_metadata(sid, user_id, {"checkpoint": cp}) is True

    row = store.messages.read_transcript(sid)[0]
    assert row.content == "edit file"
    assert row.api_content == "edit file\n\n<memory>ctx</memory>"
    assert row.display_metadata == {"typed_ask": "edit file", "checkpoint": cp}

    # Timeline carries checkpoint on bound prompts.
    tl = store.messages.read_session_timeline(sid)
    assert len(tl.entries) == 1
    assert tl.entries[0].row_id == user_id
    assert tl.entries[0].checkpoint == cp

    # Guards: non-user row, foreign session, unknown row, empty dict, and rewound row all return False.
    assert store.messages.merge_message_display_metadata(sid, reply_id, {"checkpoint": cp}) is False
    assert store.messages.merge_message_display_metadata(other, user_id, {"checkpoint": cp}) is False
    assert store.messages.merge_message_display_metadata(sid, MessageId(999_999), {"checkpoint": cp}) is False
    assert store.messages.merge_message_display_metadata(sid, user_id, {}) is False

    store.messages.deactivate_message(sid, user_id)
    assert store.messages.merge_message_display_metadata(sid, user_id, {"extra": 1}) is False
