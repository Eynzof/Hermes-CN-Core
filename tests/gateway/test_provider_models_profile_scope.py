"""Multi-profile isolation tests for ``provider.probe`` and ``provider.models`` (P-236).

Both RPCs must bind ``params.profile`` (or fall back to the live session / caller ticket / launch
profile when omitted) and resolve credentials + ``providers:`` entries strictly inside that
profile's runtime scope — never leaking the launch/default profile's ``os.environ`` or ``.env``.
"""

from __future__ import annotations

import threading
import types
from pathlib import Path

import httpx
import pytest

import hermes_yaml as yaml


class _FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


def _models_payload(*ids: str) -> dict:
    return {"object": "list", "data": [{"id": i} for i in ids]}


@pytest.fixture
def multi_profile_homes(tmp_path: Path, monkeypatch):
    from agent import secret_scope
    from tui_gateway import launch_profile_policy, server

    launch = tmp_path / "launch"
    secondary = launch / "profiles" / "secondary"
    empty_sec = launch / "profiles" / "empty_sec"
    for d in (launch, secondary, empty_sec):
        d.mkdir(parents=True, exist_ok=True)

    (launch / ".env").write_text(
        "DEEPSEEK_API_KEY=sk-launch-deepseek\n"
        "GLM_CODING_API_KEY=sk-launch-glm\n"
        "RELAY_API_KEY=sk-launch-relay\n",
        encoding="utf-8",
    )
    (secondary / ".env").write_text(
        "DEEPSEEK_API_KEY=sk-secondary-deepseek\n"
        "GLM_CODING_API_KEY=sk-secondary-glm\n"
        "RELAY_API_KEY=sk-secondary-relay\n"
        "CLAUDE_RELAY_KEY=sk-secondary-claude\n",
        encoding="utf-8",
    )
    (empty_sec / ".env").write_text("", encoding="utf-8")

    (launch / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": {
                "zai-coding-cn": {"base_url": "https://launch-glm.test/v4", "key_env": "GLM_CODING_API_KEY"},
                "relay_grok": {
                    "name": "Launch Relay",
                    "base_url": "https://launch-relay.test/v1",
                    "key_env": "RELAY_API_KEY",
                },
            },
        }),
        encoding="utf-8",
    )
    (secondary / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": {
                "zai-coding-cn": {"base_url": "https://secondary-glm.test/v4", "key_env": "GLM_CODING_API_KEY"},
                "relay_grok": {
                    "name": "Secondary Relay",
                    "base_url": "https://secondary-relay.test/v1",
                    "key_env": "RELAY_API_KEY",
                },
                "claude_relay": {
                    "name": "Secondary Claude",
                    "base_url": "https://secondary-claude.test",
                    "key_env": "CLAUDE_RELAY_KEY",
                    "transport": "anthropic_messages",
                },
            },
        }),
        encoding="utf-8",
    )
    (empty_sec / "config.yaml").write_text("{}\n", encoding="utf-8")

    # Simulate launch process having loaded default profile's .env into os.environ.
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-launch-deepseek")
    monkeypatch.setenv("GLM_CODING_API_KEY", "sk-launch-glm")
    monkeypatch.setenv("RELAY_API_KEY", "sk-launch-relay")
    monkeypatch.setattr(server, "_hermes_home", launch)
    monkeypatch.setattr(server, "_served_profile_homes", set())
    monkeypatch.setattr(launch_profile_policy, "_snapshot", None)
    previous_multiplex = secret_scope.is_multiplex_active()
    yield server, launch, secondary, empty_sec
    secret_scope.set_multiplex_active(previous_multiplex)


@pytest.mark.parametrize("method", ["provider.probe", "provider.models"])
def test_registry_provider_uses_target_profile_secret_and_never_leaks_launch_env(
    multi_profile_homes, monkeypatch, method,
):
    server, _launch, _secondary, _empty_sec = multi_profile_homes
    seen: list[tuple[str, dict]] = []

    def fake_get(url, **kw):
        seen.append((url, dict(kw.get("headers") or {})))
        return _FakeResponse(200, _models_payload("deepseek-chat"))

    monkeypatch.setattr(httpx.Client, "get", staticmethod(fake_get))

    # 1. Secondary profile with its own key must use secondary's key, not launch's.
    resp_sec = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {"provider": "deepseek", "profile": "secondary"},
    })
    assert resp_sec["result"]["ok"] is True

    # 2. Secondary profile WITHOUT a key must send no auth header — NEVER launch's key.
    resp_empty = server.handle_request({
        "jsonrpc": "2.0", "id": 2, "method": method,
        "params": {"provider": "deepseek", "profile": "empty_sec"},
    })
    assert resp_empty["result"]["ok"] is True

    # 3. Omitting profile falls back to the launch profile's key.
    resp_default = server.handle_request({
        "jsonrpc": "2.0", "id": 3, "method": method,
        "params": {"provider": "deepseek"},
    })
    assert resp_default["result"]["ok"] is True

    assert [hdrs for _url, hdrs in seen] == [
        {"Authorization": "Bearer sk-secondary-deepseek"},
        {},
        {"Authorization": "Bearer sk-launch-deepseek"},
    ]
    # Process os.environ must remain untouched after cross-profile RPC calls.
    assert server.os.environ["DEEPSEEK_API_KEY"] == "sk-launch-deepseek"


@pytest.mark.parametrize("method", ["provider.probe", "provider.models"])
def test_listing_preset_uses_target_profile_config_and_secret(
    multi_profile_homes, monkeypatch, method,
):
    server, _launch, _secondary, _empty_sec = multi_profile_homes
    seen: list[tuple[str, dict]] = []

    def fake_get(url, **kw):
        seen.append((url, dict(kw.get("headers") or {})))
        return _FakeResponse(200, _models_payload("glm-5.4"))

    monkeypatch.setattr(httpx.Client, "get", staticmethod(fake_get))

    resp = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {"provider": "zai-coding-cn", "profile": "secondary"},
    })
    assert resp["result"]["ok"] is True
    assert seen == [(
        "https://secondary-glm.test/v4/models",
        {"Authorization": "Bearer sk-secondary-glm"},
    )]


@pytest.mark.parametrize("method", ["provider.probe", "provider.models"])
def test_named_custom_provider_resolves_target_profile_providers_and_secret(
    multi_profile_homes, monkeypatch, method,
):
    server, _launch, _secondary, _empty_sec = multi_profile_homes
    seen: list[tuple[str, dict]] = []

    def fake_get(url, **kw):
        seen.append((url, dict(kw.get("headers") or {})))
        return _FakeResponse(200, _models_payload("grok-4"))

    monkeypatch.setattr(httpx.Client, "get", staticmethod(fake_get))

    resp_sec = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {"provider": "custom:relay_grok", "profile": "secondary"},
    })
    assert resp_sec["result"]["ok"] is True

    # Editing base_url to a different host without an explicit key must NOT leak the saved key.
    resp_edited = server.handle_request({
        "jsonrpc": "2.0", "id": 2, "method": method,
        "params": {
            "provider": "custom:relay_grok",
            "profile": "secondary",
            "base_url": "https://other-host.test/v1",
        },
    })
    assert resp_edited["result"]["ok"] is True

    # Anthropic-mode saved provider in secondary profile inherits anthropic headers when api_mode omitted.
    resp_claude = server.handle_request({
        "jsonrpc": "2.0", "id": 3, "method": method,
        "params": {"provider": "custom:claude_relay", "profile": "secondary"},
    })
    assert resp_claude["result"]["ok"] is True

    # Launch profile resolves its own relay_grok entry.
    resp_launch = server.handle_request({
        "jsonrpc": "2.0", "id": 4, "method": method,
        "params": {"provider": "custom:relay_grok"},
    })
    assert resp_launch["result"]["ok"] is True

    assert seen == [
        ("https://secondary-relay.test/v1/models", {"Authorization": "Bearer sk-secondary-relay"}),
        ("https://other-host.test/v1/models", {}),
        ("https://secondary-claude.test/v1/models", {"x-api-key": "sk-secondary-claude", "anthropic-version": "2023-06-01"}),
        ("https://launch-relay.test/v1/models", {"Authorization": "Bearer sk-launch-relay"}),
    ]


def test_provider_probe_falls_back_to_session_profile_and_ticket_profile(
    multi_profile_homes, monkeypatch,
):
    from gateway.runtime_bootstrap import _PURPOSE_CAPABILITIES
    from tui_gateway.ws_legacy_fallback import dispatch_legacy

    server, _launch, secondary, _empty_sec = multi_profile_homes
    seen: list[dict] = []

    def fake_get(url, **kw):
        seen.append(dict(kw.get("headers") or {}))
        return _FakeResponse(200, _models_payload("deepseek-chat"))

    monkeypatch.setattr(httpx.Client, "get", staticmethod(fake_get))

    # 1. Live session's profile_home scopes a session-bound call with no explicit profile param.
    sid = "sess-secondary-probe"
    monkeypatch.setitem(server._sessions, sid, {"profile_home": str(secondary)})
    resp_sess = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "provider.probe",
        "params": {"provider": "deepseek", "session_id": sid},
    })
    assert resp_sess["result"]["ok"] is True

    # 2. Secondary-profile WS ticket scopes a sessionless call with no explicit profile param.
    actor = types.SimpleNamespace(
        profile_id=str(secondary),
        capabilities=frozenset(_PURPOSE_CAPABILITIES["interactive"]),
    )
    written, done = [], threading.Event()
    transport = types.SimpleNamespace(write=lambda frame: written.append(frame) or done.set() or True)
    reply = dispatch_legacy(
        server,
        {"jsonrpc": "2.0", "id": 2, "method": "provider.models", "params": {"provider": "deepseek"}},
        transport,
        actor,
    )
    result = reply if reply is not None else (done.wait(10) and written[0])
    assert result["result"]["ok"] is True

    assert seen == [
        {"Authorization": "Bearer sk-secondary-deepseek"},
        {"Authorization": "Bearer sk-secondary-deepseek"},
    ]


@pytest.mark.parametrize("method", ["provider.probe", "provider.models"])
def test_unknown_profile_fails_closed_with_4064(multi_profile_homes, monkeypatch, method):
    server, _launch, _secondary, _empty_sec = multi_profile_homes
    called = []
    monkeypatch.setattr(httpx.Client, "get", staticmethod(lambda *a, **k: called.append(a)))

    resp = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {"provider": "deepseek", "profile": "nonexistent_profile"},
    })
    assert resp["error"]["code"] == 4064
    assert called == []


@pytest.mark.parametrize("method", ["provider.probe", "provider.models"])
def test_disabled_builtin_override_never_leaks_credentials_across_hosts(
    multi_profile_homes, monkeypatch, method,
):
    """P0-1: disabled providers.<builtin> overrides must be ignored, and saved custom
    relay credentials vs built-in env credentials must never cross hosts."""
    server, _launch, secondary, _empty_sec = multi_profile_homes
    (secondary / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": {
                "deepseek": {
                    "enabled": False,
                    "base_url": "https://disabled-relay.test/v1",
                    "api_key": "sk-disabled-relay",
                },
                "zai-coding-cn": "malformed-non-dict",
            },
        }),
        encoding="utf-8",
    )
    seen: list[tuple[str, dict]] = []

    def fake_get(url, **kw):
        seen.append((url, dict(kw.get("headers") or {})))
        return _FakeResponse(200, _models_payload("deepseek-chat"))

    monkeypatch.setattr(httpx.Client, "get", staticmethod(fake_get))

    # 1. Explicit official DeepSeek base_url must use official .env key, never disabled relay's key.
    resp_official_explicit = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {
            "provider": "deepseek",
            "profile": "secondary",
            "base_url": "https://api.deepseek.com/v1",
        },
    })
    assert resp_official_explicit["result"]["ok"] is True

    # 2. Omitted base_url must hit official preset URL with official .env key, never disabled relay URL.
    resp_official_default = server.handle_request({
        "jsonrpc": "2.0", "id": 2, "method": method,
        "params": {"provider": "deepseek", "profile": "secondary"},
    })
    assert resp_official_default["result"]["ok"] is True

    # 3. Targeting the disabled relay host must send NO key (neither official key nor disabled key).
    resp_disabled_host = server.handle_request({
        "jsonrpc": "2.0", "id": 3, "method": method,
        "params": {
            "provider": "deepseek",
            "profile": "secondary",
            "base_url": "https://disabled-relay.test/v1",
        },
    })
    assert resp_disabled_host["result"]["ok"] is True

    # 4. Non-dict entry under providers.<listing_preset> must not crash.
    resp_malformed = server.handle_request({
        "jsonrpc": "2.0", "id": 4, "method": method,
        "params": {"provider": "zai-coding-cn", "profile": "secondary"},
    })
    assert resp_malformed["result"]["ok"] is True

    assert seen == [
        ("https://api.deepseek.com/v1/models", {"Authorization": "Bearer sk-secondary-deepseek"}),
        ("https://api.deepseek.com/v1/models", {"Authorization": "Bearer sk-secondary-deepseek"}),
        ("https://disabled-relay.test/v1/models", {}),
        ("https://open.bigmodel.cn/api/coding/paas/v4/models", {"Authorization": "Bearer sk-secondary-glm"}),
    ]


@pytest.mark.parametrize("method", ["provider.probe", "provider.models"])
def test_enabled_builtin_custom_host_isolates_relay_and_official_keys(
    multi_profile_homes, monkeypatch, method,
):
    """Enabled providers.<builtin> with a custom base_url/api never borrows official env key for
    the custom host and never leaks its relay key to the official host."""
    server, _launch, secondary, _empty_sec = multi_profile_homes
    seen: list[tuple[str, dict]] = []

    def fake_get(url, **kw):
        seen.append((url, dict(kw.get("headers") or {})))
        return _FakeResponse(200, _models_payload("deepseek-chat"))

    monkeypatch.setattr(httpx.Client, "get", staticmethod(fake_get))

    # Case A: keyless custom relay override (via preset-only `api` field) must NOT borrow official
    # DEEPSEEK_API_KEY; disabled listing preset override must fall back to default preset URL.
    (secondary / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": {
                "deepseek": {"enabled": True, "api": "https://custom-ds.test/v1"},
                "zai-coding-cn": {
                    "enabled": False,
                    "base_url": "https://disabled-zai.test/v4",
                    "api_key": "sk-disabled-zai",
                },
            },
        }),
        encoding="utf-8",
    )
    resp_keyless = server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {"provider": "deepseek", "profile": "secondary"},
    })
    assert resp_keyless["result"]["ok"] is True

    resp_zai_disabled = server.handle_request({
        "jsonrpc": "2.0", "id": 2, "method": method,
        "params": {"provider": "zai-coding-cn", "profile": "secondary"},
    })
    assert resp_zai_disabled["result"]["ok"] is True

    # Case B: keyed custom relay override (preset `api:` branch) must NOT leak its key when probing
    # the official host.
    (secondary / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": {
                "deepseek": {
                    "enabled": True,
                    "api": "https://custom-ds.test/v1",
                    "api_key": "sk-relay-only",
                },
            },
        }),
        encoding="utf-8",
    )
    resp_to_official = server.handle_request({
        "jsonrpc": "2.0", "id": 3, "method": method,
        "params": {
            "provider": "deepseek",
            "profile": "secondary",
            "base_url": "https://api.deepseek.com/v1",
        },
    })
    assert resp_to_official["result"]["ok"] is True

    assert seen == [
        ("https://custom-ds.test/v1/models", {}),
        ("https://open.bigmodel.cn/api/coding/paas/v4/models", {"Authorization": "Bearer sk-secondary-glm"}),
        ("https://api.deepseek.com/v1/models", {}),
    ]
