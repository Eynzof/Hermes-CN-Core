"""P-101: Desktop model picks that several configured providers declare.

``_apply_model_switch`` passes the session's selected providers to
``switch_model`` and, when nothing identifies one, raises user-facing copy
without CLI flags.  The deferred (queued mid-turn) path emits that copy as-is
instead of prefixing it with "Could not switch model:".
"""

import threading
import types

import pytest

from tui_gateway import server

MICU_PROVIDERS = {"micu": {"name": "micu", "base_url": "https://relay.example/v1", "models": ["m"]}}


def _agent():
    return types.SimpleNamespace(
        provider="custom",
        model="claude-opus-5-5",
        base_url="https://elsewhere.example/v1",
        api_key="sk-test",
    )


def _session(**extra):
    return {
        "agent": _agent(),
        "session_key": "session-key",
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": False,
        **extra,
    }


@pytest.fixture
def config(monkeypatch):
    cfg = {"model": {"provider": "custom:Micu", "default": "claude-opus-5-5"}, "providers": MICU_PROVIDERS}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "hermes_cli.config.get_compatible_custom_providers",
        lambda _cfg: [{"name": "Micu", "base_url": "https://backup.example/v1"}],
    )
    return cfg


def test_preferred_providers_order_and_dedupe():
    session = {
        "model_override": {"provider": "micu"},
        "resume_runtime_overrides": {"provider_override": "micu"},
    }
    cfg = {"model": {"provider": "custom:Micu"}}

    assert server._session_preferred_providers(session, cfg) == ["micu", "custom:Micu"]
    assert server._session_preferred_providers({"model_override": {"provider": None}}, None) == []


def test_switch_model_receives_session_selection(monkeypatch, config):
    seen = {}

    def _fake(**kwargs):
        seen.update(kwargs)
        return types.SimpleNamespace(success=False, error_message="boom")

    monkeypatch.setattr("hermes_cli.model_switch.switch_model", _fake)
    session = _session(model_override={"provider": "micu"})

    with pytest.raises(ValueError):
        server._apply_model_switch("sid", session, "claude-opus-5-5")

    assert seen["preferred_providers"] == ["micu", "custom:Micu"]
    assert seen["explicit_provider"] == ""


def test_unresolvable_ambiguity_has_no_cli_flags(monkeypatch, config):
    monkeypatch.setattr(
        "hermes_cli.model_switch.switch_model",
        lambda **_kwargs: types.SimpleNamespace(
            success=False,
            error_message="'claude-opus-5-5' is declared by multiple configured providers "
            "(custom:Micu, micu). Re-run with --provider <slug> to choose which one to use.",
            ambiguous_providers=("custom:Micu", "micu"),
        ),
    )

    with pytest.raises(server.ModelSwitchUserError) as excinfo:
        server._apply_model_switch("sid", _session(), "claude-opus-5-5")

    message = str(excinfo.value)
    assert "--provider" not in message
    assert "Re-run" not in message
    assert "claude-opus-5-5" in message
    assert "Micu" in message and "micu" in message
    assert "模型选择器" in message


def test_deferred_switch_emits_user_copy_unprefixed(monkeypatch):
    emitted = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, payload)))

    def _raise(*_args, **_kwargs):
        raise server.ModelSwitchUserError("有多个渠道都提供模型 m")

    monkeypatch.setattr(server, "_apply_model_switch", _raise)
    session = _session(pending_model_switch={"raw": "m"})

    server._apply_pending_model_switch("sid", session)

    # [CN-fork] P-101 on v0.23.6: upstream reports a dropped queued switch as a warning notice (not an
    # ``error``, which Desktop paints as a failed turn); the user copy still rides it unprefixed.
    notices = [payload for event, payload in emitted if event == "notification.show"]
    assert [n["text"] for n in notices] == ["有多个渠道都提供模型 m"]
    assert "pending_model_switch" not in session


def test_deferred_switch_keeps_prefix_for_other_errors(monkeypatch):
    emitted = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, payload)))

    def _raise(*_args, **_kwargs):
        raise ValueError("model switch failed")

    monkeypatch.setattr(server, "_apply_model_switch", _raise)

    server._apply_pending_model_switch("sid", _session(pending_model_switch={"raw": "m"}))

    notices = [payload for event, payload in emitted if event == "notification.show"]
    assert [n["text"] for n in notices] == ["Could not switch model: model switch failed"]
