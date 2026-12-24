"""[CN-fork] P-128: ``nous.guest`` defaults to False in CN builds.

With guests on, a user with no Nous identity saw ``tool_search`` tell the model to "Call
manage_connections"; the call minted a guest identity on the Nous Portal and then waited up to
600 s for a connection card the CN Desktop never answers (QA F-16). With guests off nothing is
minted, no hint is given and the plain-MCP half of ``manage_connections`` keeps working.
"""
from __future__ import annotations

import json
import socket

import pytest


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def no_network(monkeypatch):
    attempts: list = []

    def refuse(*args, **_kwargs):
        attempts.append(args)
        raise OSError("network blocked by test")

    monkeypatch.setattr(socket.socket, "connect", lambda self, addr, *a, **k: refuse(addr))
    monkeypatch.setattr(socket, "create_connection", lambda addr, *a, **k: refuse(addr))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: refuse(host))
    return attempts


@pytest.fixture
def no_mint(monkeypatch):
    from hermes_cli import anon_auth

    def fail(*_args, **_kwargs):
        raise AssertionError("a guest identity must not be created")

    monkeypatch.setattr(anon_auth, "ensure_portal_identity", fail)


def test_default_config_turns_guests_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["nous"]["guest"] is False


@pytest.mark.parametrize("body", [
    None,
    "model:\n  default: x\n",
    "nous:\n  anthropic_wire: chat\n",
    "nous:\n",
    "nous:\n  guest: false\n",
])
def test_configs_without_an_explicit_true_keep_guests_off(home, body):
    if body is not None:
        (home / "config.yaml").write_text(body, encoding="utf-8")
    from hermes_cli.anon_auth import guest_allowed

    assert guest_allowed() is False


def test_an_explicit_true_still_turns_guests_on(home):
    (home / "config.yaml").write_text("nous:\n  guest: true\n", encoding="utf-8")
    from hermes_cli.anon_auth import guest_allowed

    assert guest_allowed() is True


def test_no_identity_means_no_hosted_connectors(home, no_network):
    from tools.connectors.gateway.config import connectors_available, guest_identity_pending

    assert guest_identity_pending() is False
    assert connectors_available() is False
    assert no_network == []


def _cli_tool_defs():
    from hermes_cli.config import load_config
    from tools.registry import discover_builtin_tools
    from tools.schemas import get_tool_definitions
    from tools.toolsets import _get_platform_tools

    discover_builtin_tools()
    toolsets = sorted(_get_platform_tools(load_config(), "cli"))
    # The full list the tool_search bridge is dispatched with (tools.calls), deferred tools included.
    return get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True, skip_tool_search_assembly=True)


def test_tool_search_gives_no_hosted_connector_hint(home, no_network, no_mint):
    from tools.connectors.search import connections_in_scope
    from tools.deferral import dispatch_tool_search

    defs = _cli_tool_defs()
    assert connections_in_scope(defs)  # manage_connections stays available: it also manages plain MCP
    out = json.loads(dispatch_tool_search({"queries": ["open a web page in the browser"]}, current_tool_defs=defs))
    assert "connectors" not in out
    assert "Hosted connectors are not set up" not in json.dumps(out)
    assert no_network == []


def test_manage_connections_display_answers_at_once_without_a_guest(home, no_network, no_mint):
    from tools.registry import discover_builtin_tools, registry

    discover_builtin_tools()
    out = json.loads(registry.dispatch("manage_connections", {"action": "display"}, task_id="t", session_id="s"))
    assert "error" in out
    assert no_network == []
    assert not (home / "auth.json").exists()


def test_plain_mcp_management_keeps_working(home, no_network, no_mint):
    (home / "config.yaml").write_text(
        "mcp_servers:\n  probe-local:\n    command: /usr/bin/true\n    enabled: false\n", encoding="utf-8")
    from tools.registry import discover_builtin_tools, registry

    discover_builtin_tools()
    out = json.loads(registry.dispatch("manage_connections", {"action": "status"}, task_id="t", session_id="s"))
    assert out["hosted_available"] is False
    assert [row["name"] for row in out["mcp_servers"]] == ["probe-local"]
    assert no_network == []
