"""Origin badges have the same scope, normalization and visibility on every backend."""
from __future__ import annotations

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId


def test_client_kinds_match_local_receipts_and_prefer_stored_user_markers(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    sid, other = SessionId("chat"), SessionId("other")
    for name in (sid, other):
        store.sessions.create(NewSession(session_id=name, source="gui"))
    epoch = store.runtime.begin_epoch(instance_id="test")
    admission, _ = store.admissions.admit(
        epoch=epoch, principal_id="test", session_id=sid, request_id="first",
        payload={"text": "hello", "surface_v1": {"client": {"kind": "webapp", "name": "private"}}},
    )

    def append(session=sid, *, role="user", **metadata):
        return store.messages.append(session, NewMessage(
            role=role, content="hello", platform_message_id=admission.admission_id, display_metadata=metadata,
        ))

    first = append(submission_id="first")
    foreign = append(other)
    mismatch = append(submission_id="different", client_kind=["private"])
    reply = append(role="assistant", client_kind="desktop")
    latest = append(client_kind="mobile")
    assert store.messages.message_client_kinds([first, foreign, mismatch, reply, latest]) == {
        first: "web", latest: "mobile",
    }
    assert store.messages.session_client_kinds([other, sid]) == {sid: ("web", "mobile")}
    store.messages.deactivate_message(sid, latest)
    assert store.messages.session_client_kinds([sid]) == {sid: ("web", "web")}
    assert backend.open(scope_b).messages.message_client_kinds([first]) == {}
    assert backend.open(scope_b).messages.session_client_kinds([sid]) == {}
