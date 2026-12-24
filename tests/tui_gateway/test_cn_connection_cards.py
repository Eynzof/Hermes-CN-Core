"""[CN-fork] P-137: connection cards only for a client that draws them.

Hermes CN Desktop never renders ``connection.request``; an operation opened for it held the turn until
the 600 s deadline (QA F-16 / F-18). A WebSocket client now has to declare ``connection_cards`` in
``client.capabilities``; without it the card-backed actions are refused before any operation, mint,
OAuth flow or config change. The stdio TUI and the session-authority route (CLI) keep the card.
"""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from tools.connectors import live
from tools.connectors import run as connector_run
from tools.connectors.catalog_tool import manage_catalog
from tools.connectors.mcp import run_mcp_operation
from tools.connectors.targets import McpTarget
from tools.connectors.tool import manage_connections
from tui_gateway import server
from tui_gateway.connection_capabilities import apply_client_capabilities
from tui_gateway.contracts import registry as contracts
from tui_gateway.transport import FanoutTransport, StdioTransport
from tui_gateway.ws import WSTransport

SID = "cn-connection-cards"
NOTHING_CHANGED = "没有做任何改动"


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    yield lp
    lp.close()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    live._open.clear()
    yield
    live._open.clear()


def _session(monkeypatch, transport):
    session = {"transport": transport, "agent": None, "session_key": SID, "history": [],
               "history_lock": threading.Lock(), "history_version": 0, "running": False,
               "attached_images": [], "source": "desktop"}
    monkeypatch.setitem(server._sessions, SID, session)
    return session


def _desktop_ws(loop, *, declared: bool):
    transport = WSTransport(None, loop, peer="desktop")
    if declared:
        apply_client_capabilities(transport, {"server_requests": True, "connection_cards": True})
    else:  # what Hermes CN Desktop sends today
        apply_client_capabilities(transport, {"server_requests": True})
    return transport


def _card_callback(monkeypatch, transport):
    """The real TUI-gateway callback for a session on *transport*, its emitted frames recorded."""
    _session(monkeypatch, transport)
    emitted = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, sid, payload)))
    return server._agent_cbs(SID)["connection_callback"], emitted


class RecordingBackend:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append(name)
            raise AssertionError(f"backend.{name} must not run")
        return record


class RecordingInstaller:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append(name)
            raise AssertionError(f"installer.{name} must not run")
        return record


# --- the declaration -------------------------------------------------------------------------------


def test_capabilities_contract_accepts_the_key_and_answers_it(loop):
    contract = contracts.METHODS["client.capabilities"]
    _, problem = contracts.validate_params(contract, {"server_requests": True, "connection_cards": True})
    assert problem is None
    transport = WSTransport(None, loop)
    assert transport.connection_cards is False
    answer = apply_client_capabilities(transport, {"connection_cards": True})
    assert transport.connection_cards is True and answer["connection_cards"] is True
    apply_client_capabilities(transport, {"server_requests": True})  # a key it does not name keeps it
    assert transport.connection_cards is True


def test_stdio_transport_takes_no_declaration():
    transport = StdioTransport(lambda: None, threading.Lock())
    apply_client_capabilities(transport, {"connection_cards": True})  # no attribute: ignored, no error


# --- who draws the card ----------------------------------------------------------------------------


def test_renderable_follows_the_attached_clients(monkeypatch, loop):
    undeclared, declared = _desktop_ws(loop, declared=False), _desktop_ws(loop, declared=True)
    cases = [
        (undeclared, False),
        (declared, True),
        (FanoutTransport(undeclared, declared), True),
        (FanoutTransport(undeclared, _desktop_ws(loop, declared=False)), False),
        (StdioTransport(lambda: None, threading.Lock()), True),
        (server._detached_ws_transport, False),
    ]
    for transport, expected in cases:
        callback, _ = _card_callback(monkeypatch, transport)
        assert callback.renderable() is expected, transport


def test_unknown_session_keeps_the_card():
    assert server._session_renders_connection_cards("no-such-session") is True


# --- undeclared WebSocket client: refused at once, nothing changed -----------------------------------


@pytest.mark.parametrize("action", ["install", "enable", "disable", "remove", "authorize"])
def test_mcp_actions_refused_without_side_effects(monkeypatch, loop, action):
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=False))
    monkeypatch.setattr("tools.connectors.mcp.validate_mcp_names", lambda *_a, **_k: None)
    monkeypatch.setattr("tools.connectors.mcp.build_install_plan",
                        lambda t: SimpleNamespace(required_env=[], launch=None, is_update=False))
    backend = RecordingBackend()
    target = McpTarget(name="rdqa_echo", command="rdqa-echo") if action == "install" else "rdqa_echo"
    out = json.loads(run_mcp_operation([target], action, connection_callback=callback,
                                       session_id=SID, backend=backend))
    assert NOTHING_CHANGED in out["error"] and "设置 → MCP" in out["error"]
    assert backend.calls == [] and emitted == [] and live._open == {}


def test_mcp_enable_through_the_tool_names_the_server(monkeypatch, loop):
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=False))
    monkeypatch.setattr("tools.connectors.mcp.validate_mcp_names", lambda *_a, **_k: None)
    backend = RecordingBackend()
    out = json.loads(manage_connections(
        {"action": "enable", "connectors": [{"name": "rdqa_echo", "mcp": True}]},
        mcp_backend=backend, session_id=SID, connection_callback=callback, card_surface=True,
    ))
    assert "启用" in out["error"] and "'rdqa_echo'" in out["error"]
    assert backend.calls == [] and emitted == [] and live._open == {}


@pytest.mark.parametrize("kind, action, names", [
    ("mcp", "install", ["linear"]), ("mcp", "enable", ["notes"]), ("mcp", "disable", ["notes"]),
    ("mcp", "remove", ["notes"]), ("mcp", "authorize", ["notes"]), ("connector", "connect", ["gmail"]),
    ("display", "display", []), ("catalog", "install", ["some-plugin"]),
])
def test_refusal_rules_out_the_ways_around_it(kind, action, names):
    """Told only not to retry this tool, a model installed through the terminal or config.yaml instead."""
    error = json.loads(connector_run.no_card_error(kind, action, names))["error"]
    assert error.startswith(NOTHING_CHANGED) and "用户本人" in error
    for way_around in ("终端", "hermes 命令", "config.yaml", "其他工具"):
        assert way_around in error.split("不要用", 1)[1].split("。", 1)[0]
    assert "不要再调用任何工具，直接回复用户" in error
    assert all(f"'{name}'" in error for name in names)
    assert ("服务地址和认证方式" in error) is (kind == "mcp" and action == "install")


@pytest.mark.parametrize("action", ["connect", "reconnect"])
def test_hosted_connect_refused_before_any_portal_client(monkeypatch, loop, action):
    """A user signed in to Nous Portal (connectors available) is covered too: no client, no mint."""
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=False))
    out = json.loads(manage_connections(
        {"action": action, "connectors": ["gmail"]},
        client_factory=lambda: pytest.fail("no portal client may be built"),
        session_id=SID, connection_callback=callback, connectors_available=lambda: True, card_surface=True,
    ))
    assert NOTHING_CHANGED in out["error"] and "'gmail'" in out["error"]
    assert emitted == [] and live._open == {}


def test_hosted_display_refused_before_any_portal_client(monkeypatch, loop):
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=False))
    out = json.loads(manage_connections(
        {"action": "display", "connectors": ["gmail"]},
        client_factory=lambda: pytest.fail("no portal client may be built"),
        session_id=SID, connection_callback=callback, connectors_available=lambda: True, card_surface=True,
    ))
    assert NOTHING_CHANGED in out["error"]
    assert emitted == [] and live._open == {}


def test_catalog_install_refused_without_side_effects(monkeypatch, loop):
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=False))
    installer = RecordingInstaller()
    out = json.loads(manage_catalog(
        {"action": "install", "items": [{"kind": "plugin", "id": "some-plugin"}]},
        session_id=SID, connection_callback=callback, card_surface=True, installer=installer,
    ))
    assert NOTHING_CHANGED in out["error"] and "'some-plugin'" in out["error"]
    assert installer.calls == [] and emitted == [] and live._open == {}


def test_status_and_rename_unchanged(monkeypatch, loop):
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=False))
    monkeypatch.setattr("tools.connectors.tool.build_mcp_status_rows",
                        lambda names, flt: [{"name": "rdqa_echo", "status": "disabled"}])
    status = json.loads(manage_connections(
        {"action": "status", "kind": "mcp"}, session_id=SID, connection_callback=callback,
        connectors_available=lambda: False, card_surface=True,
    ))
    assert status["mcp_servers"] == [{"name": "rdqa_echo", "status": "disabled"}]
    renamed = manage_connections(
        {"action": "rename", "connectors": [{"name": "gmail", "alias": "work", "to": "personal"}]},
        session_id=SID, connection_callback=callback, connectors_available=lambda: True, card_surface=True,
    )
    assert NOTHING_CHANGED not in renamed
    assert emitted == []


# --- declared client, stdio TUI, session-authority (CLI) route: the card as before -------------------


def _answer_skip_when_drawn(emitted_payloads):
    """A card that the user skips as soon as it is drawn."""
    def answer(payload):
        emitted_payloads.append(payload)

        def skip():
            operation = live.get_by_op_id(payload["op_id"])
            connector_run.respond(operation, json.dumps(
                {"targets": [{"name": t["name"], "status": "skipped"} for t in payload["targets"]]}))
        threading.Thread(target=skip, daemon=True).start()
    return answer


def _enable_through_card(monkeypatch, callback):
    monkeypatch.setattr("tools.connectors.mcp.validate_mcp_names", lambda *_a, **_k: None)
    backend = RecordingBackend()
    out = json.loads(run_mcp_operation(["rdqa_echo"], "enable", connection_callback=callback,
                                       session_id=SID, backend=backend))
    assert out["status"] == "settled"
    assert [t["state"] for t in out["targets"]] == ["skipped"]
    assert backend.calls == [] and live._open == {}


def _wrap_real_callback(callback, drawn):
    """Keep the real callback's ``renderable`` and emit, and answer the card it draws."""
    answer = _answer_skip_when_drawn(drawn)

    def wrapped(payload):
        callback(payload)
        answer(payload)
    wrapped.renderable = callback.renderable
    return wrapped


def test_declared_desktop_still_gets_the_card(monkeypatch, loop):
    callback, emitted = _card_callback(monkeypatch, _desktop_ws(loop, declared=True))
    drawn = []
    _enable_through_card(monkeypatch, _wrap_real_callback(callback, drawn))
    assert len(drawn) == 1 and [e[0] for e in emitted][:1] == ["connection.request"]


def test_stdio_tui_still_gets_the_card(monkeypatch):
    callback, emitted = _card_callback(monkeypatch, StdioTransport(lambda: None, threading.Lock()))
    drawn = []
    _enable_through_card(monkeypatch, _wrap_real_callback(callback, drawn))
    assert len(drawn) == 1 and [e[0] for e in emitted][:1] == ["connection.request"]


def test_plain_callback_without_probe_still_gets_the_card(monkeypatch):
    """The session-authority route (CLI's GatewayAgent, gateway/local_desktop_ui.py) installs a plain
    lambda with no ``renderable``: unchanged."""
    drawn = []
    _enable_through_card(monkeypatch, _answer_skip_when_drawn(drawn))
    assert len(drawn) == 1


def test_local_desktop_ui_callback_has_no_probe():
    import inspect

    from gateway import local_desktop_ui
    source = inspect.getsource(local_desktop_ui)
    assert 'agent.connection_callback = lambda payload: publish("connection.request"' in source


def test_broken_probe_keeps_the_card():
    def callback(_payload):
        return None

    def broken():
        raise RuntimeError("registry unreadable")
    callback.renderable = broken
    assert connector_run.card_unrenderable(callback) is False
    assert connector_run.card_unrenderable(None) is False
