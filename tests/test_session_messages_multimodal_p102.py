"""CN fork P-102 (Desktop #739): multimodal user rows must not 500 the history.

A user message with an attached image is stored as ``\\x00json:[...]`` and read
back as a list of parts. The REST history normalizer used to call ``.strip()``
on it, so ``GET /api/sessions/{id}/messages`` failed for the whole session and
Desktop showed an empty conversation.
"""

from __future__ import annotations

import pytest

from hermes_state import SessionDB


@pytest.fixture
def web_client(monkeypatch, _isolate_hermes_home):
    try:
        from starlette.testclient import TestClient
    except ImportError:  # pragma: no cover
        pytest.skip("fastapi/starlette not installed")

    import hermes_state
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from hermes_constants import get_hermes_home

    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", get_hermes_home() / "state.db")
    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


def test_history_with_image_user_message_returns_200(web_client):
    parts = [
        {"type": "text", "text": "[Hermes UI Image]\nname=image.png\nwhat is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
    ]
    store = SessionDB()
    try:
        store.create_session(session_id="img-739", source="desktop")
        store.append_message(session_id="img-739", role="user", content=parts)
        store.append_message(session_id="img-739", role="assistant", content="a cat")
    finally:
        store.close()

    for path in (
        "/api/sessions/img-739/messages",
        "/api/sessions/img-739/messages?limit=1&offset=0",
    ):
        resp = web_client.get(path)
        assert resp.status_code == 200, resp.text
    messages = web_client.get("/api/sessions/img-739/messages").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["content"] == parts
