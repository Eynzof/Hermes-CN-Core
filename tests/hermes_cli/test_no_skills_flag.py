"""``--no-skills``: skip bundled-skills sync and exclude skills from this launch's prompt."""

from __future__ import annotations

import argparse
import os
import types

import pytest

from hermes_cli._parser import build_top_level_parser
from hermes_cli.gateway_chat import _requested_policy


def _parse(argv):
    parser, _subparsers, chat_parser = build_top_level_parser()
    chat_parser.set_defaults(func=argparse.ArgumentParser().error)  # never called; parse only
    return parser.parse_args(argv)


def test_flag_parses_at_top_level_and_after_chat_and_propagates() -> None:
    assert _parse(["--no-skills", "chat"]).no_skills is True
    assert _parse(["chat", "--no-skills"]).no_skills is True
    assert getattr(_parse(["chat"]), "no_skills", False) is False


def test_gateway_requested_policy_carries_no_skills() -> None:
    policy = _requested_policy(argparse.Namespace(no_skills=True, source=None))
    assert policy.get("no_skills") is True
    assert "no_skills" not in _requested_policy(argparse.Namespace(no_skills=False, source=None))


def test_gateway_session_policy_accepts_and_exposes_no_skills() -> None:
    from gateway.session_policy import build_policy

    config = {"model": {"default": "m", "provider": "auto"}, "agent": {}, "platform_toolsets": {}}
    policy = build_policy({"model": "m", "no_skills": True, "source": "cli"}, config)
    assert policy.no_skills is True
    assert build_policy({"model": "m", "source": "cli"}, config).no_skills is False
    with pytest.raises(Exception):
        build_policy({"model": "m", "no_skills": "yes", "source": "cli"}, config)


def test_skills_prompt_and_auto_load_are_empty_when_skip_skills() -> None:
    from agent import system_prompt as sp

    agent = types.SimpleNamespace(
        skip_skills=True,
        skip_context_files=False,
        valid_tool_names={"skills_list", "skill_view", "skill_manage"},
        platform="cli",
        session_id="s",
        _auto_load_skills_resolved=True,
        _auto_load_skills_result=("auto-loaded skill block", [], []),
    )
    assert sp._skills_prompt(agent) == ""
    assert sp._auto_load_parts(agent) == []


def test_cli_launch_policy_and_checkpoints_rule_carry_no_skills() -> None:
    from hermes_cli.cli_init_mixin import _gateway_launch

    cli = argparse.Namespace(
        model="", _explicit_model_override=False, _explicit_provider=None,
        _explicit_api_key=None, _explicit_base_url=None, enabled_toolsets=None,
        _explicit_toolsets=False, _explicit_reasoning=None, _explicit_max_turns=None,
        _explicit_checkpoints=False, pass_session_id=False, ignore_rules=False,
        _explicit_run_budget=None, verbose=False, _preload_skills_requested=None,
        _explicit_ignore_rules=False, no_skills=True,
    )
    launch = _gateway_launch(cli)
    assert launch["no_skills"] is True

    from cli import HermesCLI
    shell = object.__new__(HermesCLI)
    shell._init_checkpoints_and_rules(False, False, False, True)
    assert shell.no_skills is True


def test_startup_skills_sync_is_skipped_when_no_skills(monkeypatch) -> None:
    import hermes_cli.main as main_mod

    called = []
    fake_skills = types.ModuleType("tools.skills_sync")
    fake_skills.sync_skills = lambda quiet=True: called.append("sync")
    monkeypatch.setitem(__import__("sys").modules, "tools.skills_sync", fake_skills)
    monkeypatch.setenv("HERMES_NO_SKILLS", "1")
    assert main_mod._sync_bundled_skills_for_startup() is False
    assert called == []


def test_background_review_defaults_off_for_in_process_oneshot(monkeypatch) -> None:
    from agent.background_review import load_background_review_settings
    from gateway.session_finite import finite_turn_required

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    assert finite_turn_required() is None
    enabled, task = load_background_review_settings()
    assert enabled is False and task == {}

def test_agent_constructor_forwards_skip_skills_to_init_agent() -> None:
    """The gateway/CLI pass skip_skills=... to AIAgent; its forwarder and init_agent must both accept it."""
    import inspect

    from agent.agent_init import init_agent
    from run_agent import AIAgent

    assert "skip_skills" in inspect.signature(AIAgent.__init__).parameters
    assert "skip_skills" in inspect.signature(init_agent).parameters


def _chat_args(**overrides):
    base = dict(
        command="chat", query=None, model=None, provider=None, toolsets=None, skills=None,
        verbose=None, quiet=False, image=None, resume=None, worktree=False, checkpoints=False,
        pass_session_id=False, max_turns=None, output_format="text", tui=True, cli=False,
        safe_mode=False, ignore_user_config=False, continue_last=None, yolo=False,
        ignore_rules=False, source=None, query_file=None, oneshot_exit=False, compact=False,
        run_budget=None, reasoning=None, accept_hooks=False, tui_dev=False, tui_native=False,
        no_skills=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


@pytest.fixture
def tui_launch(monkeypatch):
    import hermes_cli.main as m

    calls = {}

    def fake_launch_tui(resume_session_id=None, **kwargs):
        calls["resume"] = resume_session_id
        calls.update(kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(m, "_launch_tui", fake_launch_tui)
    for name in ("_resolve_chat_session_args", "_warn_retired_xai_models",
                 "_start_chat_background_prefetch", "_pin_kanban_board_env",
                 "_confirm_startup_expensive_model_override", "_guard_noninteractive_user_config",
                 "_apply_safe_mode", "_apply_user_config_bypass", "_refuse_unforwarded_tui_flags"):
        monkeypatch.setattr(m, name, lambda *a, **k: None)
    monkeypatch.setattr(m, "_resolve_use_tui", lambda args: True)
    monkeypatch.setattr(m, "_has_any_provider_configured", lambda: True)
    import hermes_cli.observability.shared_metrics_consent as consent
    monkeypatch.setattr(consent, "offer_consent_before_chat", lambda args: None)
    return m, calls


def test_tui_launch_does_not_forward_no_skills_and_exports_the_env_marker(tui_launch, monkeypatch) -> None:
    """``cmd_chat`` must never pass ``no_skills`` to ``_launch_tui`` (it has no such parameter).

    The flag rides the transient ``HERMES_NO_SKILLS`` env marker instead, which the TUI
    child and the gateway it starts inherit.
    """
    m, calls = tui_launch
    monkeypatch.delenv("HERMES_NO_SKILLS", raising=False)
    with pytest.raises(SystemExit):
        m.cmd_chat(_chat_args(no_skills=True))
    assert "no_skills" not in calls  # would raise TypeError on the real _launch_tui
    assert calls["resume"] is None
    assert os.environ.get("HERMES_NO_SKILLS") == "1"


def test_tui_launch_without_the_flag_leaves_env_and_kwargs_clean(tui_launch, monkeypatch) -> None:
    m, calls = tui_launch
    monkeypatch.delenv("HERMES_NO_SKILLS", raising=False)
    with pytest.raises(SystemExit):
        m.cmd_chat(_chat_args())
    assert "no_skills" not in calls
    assert "HERMES_NO_SKILLS" not in os.environ
    assert calls["accept_hooks"] is False


def test_launch_tui_signature_matches_the_chat_passthrough_keys() -> None:
    """Every ``_CHAT_PASSTHROUGH`` keyword forwarded to the TUI must be a real parameter."""
    import inspect

    import hermes_cli.main as m
    from hermes_cli.main_tui_launch import _launch_tui

    params = inspect.signature(_launch_tui).parameters
    forwarded = {k for k, _d in m._CHAT_PASSTHROUGH} - {"resume", "no_skills"}
    assert forwarded <= set(params), sorted(forwarded - set(params))
