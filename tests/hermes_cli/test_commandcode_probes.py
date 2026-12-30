"""Custom CommandCode endpoints also require session IDs for one-token setup probes."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from hermes_cli import doctor_connectivity
from hermes_cli.web_routers.config_env import _probe_transport_route

_BASE = "https://api.commandcode.ai/provider/v1"
_HEADER = "CommandCode-Session-Id"


@pytest.mark.parametrize("mode", ["chat_completions", "codex_responses", "anthropic_messages"])
def test_custom_transport_probe(mode):
    client = AsyncMock()
    client.post.return_value = httpx.Response(200)
    headers = {"Authorization": "Bearer test-key"}
    asyncio.run(_probe_transport_route(client, _BASE, mode, "m", headers))
    sent = client.post.call_args.kwargs["headers"]
    assert sent[_HEADER].startswith("oneshot-")
    assert sent["Authorization"] == headers["Authorization"]


def test_doctor_messages_probe(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: kwargs["headers"])
    headers = doctor_connectivity._anthropic_messages_probe(_BASE, "test-key")
    assert headers[_HEADER].startswith("oneshot-")
    assert headers["Authorization"] == "Bearer test-key"


def test_probe_preserves_pinned_session_without_copying_other_defaults(monkeypatch):
    defaults = {_HEADER.lower(): "pin", "X-Unrelated": "private"}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: {"model": {"default_headers": defaults}})
    client = AsyncMock()
    client.post.return_value = httpx.Response(200)
    asyncio.run(_probe_transport_route(client, _BASE, "codex_responses", "m", {}))
    sent = httpx.Headers(client.post.call_args.kwargs["headers"])
    assert sent.get_list(_HEADER) == ["pin"]
    assert "X-Unrelated" not in sent


@pytest.mark.parametrize("name,base_env,expects_session", [
    ("CommandCode (Anthropic)", "COMMANDCODE_ANTHROPIC_BASE_URL", True),
    ("Other gateway", "OTHER_BASE_URL", False),
])
def test_doctor_uses_provider_identity_on_an_anthropic_relay(monkeypatch, name, base_env, expects_session):
    sent = []

    def record(url, **kwargs):
        sent.append((url, httpx.Headers(kwargs["headers"])))
        return httpx.Response(200)

    monkeypatch.setenv("TEST_RELAY_KEY", "test-key")
    monkeypatch.setenv(base_env, "https://relay.example/anthropic")
    monkeypatch.setattr(httpx, "post", record)
    doctor_connectivity._probe_apikey_provider(name, ("TEST_RELAY_KEY",), None, base_env, True)
    (url, headers), = sent
    assert url == "https://relay.example/anthropic/v1/messages"
    if expects_session:
        assert headers[_HEADER].startswith("oneshot-")
    else:
        assert _HEADER not in headers


def test_direct_probe_drops_invalid_and_duplicate_session_headers():
    client = AsyncMock()
    client.post.return_value = httpx.Response(200)
    headers = {_HEADER: "", _HEADER.lower(): "坏值", "X-Trace": "keep"}
    asyncio.run(_probe_transport_route(client, _BASE, "chat_completions", "m", headers))
    sent = httpx.Headers(client.post.call_args.kwargs["headers"])
    assert len(sent.get_list(_HEADER)) == 1 and sent[_HEADER].startswith("oneshot-")
    assert sent["X-Trace"] == "keep"
