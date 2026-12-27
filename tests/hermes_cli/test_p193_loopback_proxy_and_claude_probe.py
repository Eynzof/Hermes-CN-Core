"""[CN-fork] P-193 invariant tests:
1. Loopback LLM base_urls always bypass env HTTP(S)/ALL_PROXY even when NO_PROXY is unset.
2. Passive Claude Code status probes (dashboard OAuth card and /model picker) never invoke
   ``security ... -w`` or export raw secrets from macOS Keychain, and respect
   ``auth.adopt_external_logins: false``.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from agent.process_bootstrap import _get_proxy_for_base_url, build_keepalive_http_client

_PROXY_KEYS = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "ALL_PROXY",
    "https_proxy",
    "http_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:3425/v1",
        "http://127.0.0.1:15721",
        "http://localhost:11434/v1",
        "http://[::1]:1234/v1",
        "127.0.0.1:7899/v1",
    ],
)
def test_loopback_base_url_bypasses_env_proxy_without_no_proxy(monkeypatch, base_url):
    for key in _PROXY_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")

    assert _get_proxy_for_base_url(base_url) is None

    client = build_keepalive_http_client(base_url)
    assert client is not None
    try:
        pool_types = [
            type(mount._pool).__name__
            for mount in client._mounts.values()
            if mount is not None and hasattr(mount, "_pool")
        ]
        assert "HTTPProxy" not in pool_types
    finally:
        client.close()


def test_non_loopback_base_url_still_uses_env_proxy(monkeypatch):
    for key in _PROXY_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")

    assert _get_proxy_for_base_url("https://api.openai.com/v1") == "http://127.0.0.1:7890"


def test_claude_code_status_file_probe_hides_secret_and_respects_adopt_flag(tmp_path, monkeypatch):
    from hermes_cli.web_server_oauth import _claude_code_only_status

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    secret_token = "sk-ant-oat01-must-never-leak-to-status"
    (claude_dir / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": secret_token,
                    "refreshToken": "sk-ant-ort01-secret-refresh",
                    "expiresAt": int(time.time() * 1000) + 3_600_000,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    # Opt-in enabled (default): metadata presence reported, no secret preview leaked.
    status = _claude_code_only_status()
    assert status["logged_in"] is True
    assert status["source"] == "claude_code_cli"
    assert status.get("token_preview", "") == ""
    assert secret_token[-6:] not in json.dumps(status)

    # Explicit opt-out: auth.adopt_external_logins: false -> logged out without reading creds.
    (hermes_home / "config.yaml").write_text("auth:\n  adopt_external_logins: false\n", encoding="utf-8")
    status_disabled = _claude_code_only_status()
    assert status_disabled["logged_in"] is False


@pytest.mark.platforms("macos")
def test_passive_claude_status_never_passes_secret_flag_to_security(tmp_path, monkeypatch):
    """On macOS, passive status & model-picker probes must never call ``security ... -w`` or ``-g``."""
    from hermes_cli.web_server_oauth import _claude_code_only_status

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    empty_claude = tmp_path / "no-claude-file"
    empty_claude.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(empty_claude))

    invoked_argvs: list[list[str]] = []

    def _fake_run(argv, *args, **kwargs):
        invoked_argvs.append(list(argv))
        assert "-w" not in argv, f"passive status invoked security with -w: {argv}"
        assert "-g" not in argv, f"passive status invoked security with -g: {argv}"
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("agent.anthropic_credentials.subprocess.run", _fake_run)

    status = _claude_code_only_status()
    assert status["logged_in"] is True
    assert status["source"] == "claude_code_cli"
    assert status.get("token_preview", "") == ""
    assert invoked_argvs == [["security", "find-generic-password", "-s", "Claude Code-credentials"]]


@pytest.mark.platforms("macos")
def test_model_picker_overlay_probe_never_passes_secret_flag_to_security(tmp_path, monkeypatch):
    """On macOS, ``/model`` discovery for ``anthropic`` must not invoke ``security ... -w``."""
    from types import SimpleNamespace
    from hermes_cli.model_switch_providers import _overlay_has_creds

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    empty_claude = tmp_path / "no-claude-file"
    empty_claude.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(empty_claude))
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)

    invoked_argvs: list[list[str]] = []

    def _fake_run(argv, *args, **kwargs):
        invoked_argvs.append(list(argv))
        assert "-w" not in argv, f"picker probe invoked security with -w: {argv}"
        assert "-g" not in argv, f"picker probe invoked security with -g: {argv}"
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("agent.anthropic_credentials.subprocess.run", _fake_run)
    builder = SimpleNamespace(for_picker=True)
    overlay = SimpleNamespace(auth_type="api_key", extra_env_vars=())

    assert _overlay_has_creds(builder, "anthropic", "anthropic", overlay) is True
    assert invoked_argvs == [["security", "find-generic-password", "-s", "Claude Code-credentials"]]
