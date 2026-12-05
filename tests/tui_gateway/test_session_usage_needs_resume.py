"""CN-fork P-094: session.usage on a reaped runtime answers "resume first".

The desktop keeps polling usage for the runtime id it last held. Once that
runtime is detached/reaped, every poll used to return a 4001 error and write a
"session-scoped RPC rejected" WARNING to gui.log/errors.log. It now returns an
explicit ``needs_resume`` result and logs nothing above DEBUG.
"""

import logging

from tui_gateway import server
from tui_gateway.transport import bind_transport, reset_transport


def _call(req):
    token = bind_transport(None)
    try:
        return server.handle_request(req)
    finally:
        reset_transport(token)


def _clear_sessions():
    for session in list(server._sessions.values()):
        server._teardown_session(session)
    server._sessions.clear()


def test_usage_for_reaped_runtime_needs_resume(caplog):
    _clear_sessions()
    with caplog.at_level(logging.DEBUG):
        resp = _call({"id": "u1", "method": "session.usage", "params": {"session_id": "gone-sid"}})

    assert resp == {
        "jsonrpc": "2.0",
        "id": "u1",
        "result": {"needs_resume": True, "session_id": "gone-sid"},
    }
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []


def test_other_session_rpcs_still_reject_reaped_runtime(caplog):
    """Only usage changes; a real action on a reaped id is still a 4001 + WARNING."""
    _clear_sessions()
    with caplog.at_level(logging.WARNING, logger="tui_gateway.server"):
        resp = _call({"id": "c1", "method": "session.context_breakdown", "params": {"session_id": "gone-sid"}})
    assert resp["error"]["code"] == 4001
    assert any("session-scoped RPC rejected" in r.getMessage() for r in caplog.records)
