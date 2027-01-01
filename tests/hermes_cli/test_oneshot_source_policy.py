"""``--oneshot`` + ``--source tool``: one-shot footprint is independent of stored source label."""

import argparse
import asyncio
from types import SimpleNamespace

import pytest


def _policy_cfg():
    return {"model": {"default": "m", "provider": "auto"}, "agent": {}, "platform_toolsets": {}}


def test_build_policy_carries_oneshot_independent_of_source(tmp_path):
    from gateway.session_policy import build_policy

    base = {"model": "m", "cwd": str(tmp_path)}
    tool_oneshot = build_policy({**base, "source": "tool", "oneshot": True}, _policy_cfg())
    assert tool_oneshot.source == "tool"
    assert tool_oneshot.platform == "cli"
    assert tool_oneshot.oneshot is True
    # persisted request_json round-trips through restore_policy / asdict shape
    import json
    from dataclasses import asdict
    from gateway.session_policy import LocalSessionPolicy
    restored = LocalSessionPolicy(**json.loads(json.dumps(asdict(tool_oneshot))))
    assert restored.oneshot is True and restored.source == "tool"

    plain_tool = build_policy({**base, "source": "tool"}, _policy_cfg())
    assert plain_tool.oneshot is False
    labelled = build_policy({**base, "source": "oneshot"}, _policy_cfg())
    assert labelled.oneshot is True
    with pytest.raises(Exception):
        build_policy({**base, "source": "tool", "oneshot": "yes"}, _policy_cfg())


def _patch_chat_gateway(monkeypatch, parameters):
    from gateway.session_policy import CREATE_FIELDS
    import hermes_cli.gateway_chat as gc

    params = sorted(set(parameters)) if parameters is not None else sorted(CREATE_FIELDS | {"title"})
    calls = {}

    class FakeClient:
        async def rpc(self, method, **kwargs):
            if method == "runtime.describe":
                return {"session_create": {"sources": ["cli", "tool", "oneshot"], "parameters": params}}
            if method == "session.create":
                calls["create"] = kwargs
                return {"stored_session_id": "stored-1", "info": {}, "messages": []}
            raise AssertionError(f"unexpected rpc {method}")

    class FakeCM:
        async def __aenter__(self):
            return FakeClient()

        async def __aexit__(self, *a):
            return False

    class FakeView:
        def __init__(self, client, snapshot, quiet=False, emitter=None, usage_file=None):
            calls["view_quiet"] = quiet

        def bind_session(self, sid):
            pass

        async def run(self, query, oneshot=False):
            calls["run"] = (query, oneshot)
            return 0

    monkeypatch.setattr(gc, "connect_gateway", lambda: FakeCM())
    monkeypatch.setattr("hermes_cli.gateway_chat_view.GatewayChatView", FakeView)
    return calls


def test_run_gateway_chat_sends_oneshot_true_with_source_tool(monkeypatch):
    from gateway.session_policy import CREATE_FIELDS
    calls = _patch_chat_gateway(monkeypatch, CREATE_FIELDS | {"title"})
    args = argparse.Namespace(oneshot="solve the task", oneshot_exit=False, quiet=True, source="tool")
    rc = asyncio.run(__import__("hermes_cli.gateway_chat", fromlist=["run_gateway_chat"]).run_gateway_chat(args))
    assert rc == 0
    create = calls["create"]
    assert create["source"] == "tool"
    assert create["oneshot"] is True
    assert calls["run"] == ("solve the task", True)


def test_run_gateway_chat_degrades_gracefully_on_old_gateway_without_oneshot_param(monkeypatch):
    from gateway.session_policy import CREATE_FIELDS
    old_params = (CREATE_FIELDS - {"oneshot"}) | {"title"}
    calls = _patch_chat_gateway(monkeypatch, old_params)
    args = argparse.Namespace(oneshot="solve", oneshot_exit=False, quiet=True, source="tool")
    from hermes_cli.gateway_chat import run_gateway_chat
    rc = asyncio.run(run_gateway_chat(args))
    assert rc == 0
    assert calls["create"]["source"] == "tool"
    assert "oneshot" not in calls["create"]


def test_non_oneshot_source_tool_keeps_oneshot_false(monkeypatch):
    from gateway.session_policy import CREATE_FIELDS
    calls = _patch_chat_gateway(monkeypatch, CREATE_FIELDS | {"title"})
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    args = argparse.Namespace(oneshot=None, oneshot_exit=False, query=None, q=None, quiet=False, source="tool")
    from hermes_cli.gateway_chat import run_gateway_chat
    rc = asyncio.run(run_gateway_chat(args))
    assert rc == 0
    assert calls["create"]["source"] == "tool"
    assert not calls["create"].get("oneshot")


def test_is_single_query_session_and_slim_prompt_and_terminal_schema_in_policy_scope(monkeypatch, tmp_path):
    from gateway.session_policy import build_policy, policy_scope
    from agent.oneshot_footprint import agent_is_oneshot, is_single_query_session
    from agent import system_prompt as sp
    from toolsets import agent_tool_surface

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    policy = build_policy(
        {"model": "m", "source": "tool", "oneshot": True, "cwd": str(tmp_path)},
        {**_policy_cfg(), "tools": {"tool_search": {"enabled": False, "surface_budget_tokens": 0, "defer_max_tools": 0, "defer_max_tokens": 200000, "auto_context_ratio": 1.0}, "connectors": {"enabled": False}}},
    )
    workspace = tmp_path
    (workspace / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    with policy_scope(policy):
        assert is_single_query_session() is True
        agent = SimpleNamespace(
            load_soul_identity=False, skip_context_files=True,
            valid_tool_names={"terminal", "read_file", "write_file", "patch", "search_files"},
            _task_completion_guidance=True, _tool_use_enforcement=False, _environment_probe=False,
            _verification_discipline_guidance=True, _parallel_tool_call_guidance=True,
            _kanban_worker_guidance="", _memory_store=None, _memory_manager=None,
            model="deepseek-v4.1-flash", provider="custom", platform="cli", pass_session_id=False,
            session_id="s", _emit_status=lambda *_a, **_k: None,
            _memory_enabled=False, _user_profile_enabled=False, skip_skills=True,
            _bot_chat_timeless_prompt=False,
        )
        assert agent_is_oneshot(agent) is True
        assert agent_is_oneshot(agent) is True  # cached on agent
        full = "\n\n".join(p for p in sp.build_system_prompt_parts(agent).values() if p)
        assert sp.STEER_CHANNEL_NOTE not in full
        assert "Active Hermes profile" not in full
        assert "Workspace: " in full

        raw_tools = [
            {"type": "function", "function": {"name": "terminal", "description": "x pty/notify/heartbeat/persist_on_release need background=true.", "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command to run (optional for mode='interactive')."},
                    "shell": {"type": "string"}, "workdir": {"type": "string"}, "timeout": {"type": "integer"},
                    "background": {"type": "boolean"}, "pty": {"type": "boolean"}, "notify": {"type": "boolean"},
                },
            }}},
        ]
        slim = agent_tool_surface(agent, raw_tools)
        term_props = slim[0]["function"]["parameters"]["properties"]
        assert set(term_props) == {"command", "shell", "workdir", "timeout", "background"}
        assert "mode='interactive'" not in term_props["command"].get("description", "")
        assert "pty/notify" not in slim[0]["function"]["description"]

    # Non-oneshot --source tool inside its own policy scope stays non-oneshot.
    tool_only = build_policy({"model": "m", "source": "tool", "cwd": str(tmp_path)}, _policy_cfg())
    with policy_scope(tool_only):
        assert is_single_query_session() is False


def test_oneshot_prune_defaults_scale_on_large_window_and_explicit_config_wins(monkeypatch, tmp_path):
    from agent.oneshot_footprint import oneshot_prune_thresholds

    assert oneshot_prune_thresholds(1_000_000) == (500_000, 0)
    assert oneshot_prune_thresholds(64_000) == (32_000, 8_000)
    assert oneshot_prune_thresholds(None) == (32_000, 8_000)

    from agent.compression_config import _parse_compression_config
    import contextlib, io
    from hermes_state import SessionDB
    from run_agent import AIAgent

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    cfg = {
        "compression": {"enabled": True, "proactive_prune_tokens": 0, "proactive_prune_rearm_tokens": 0},
        "model": {"default": "deepseek-v4.1-flash", "provider": "custom", "context_length": 1_000_000},
        "sessions": {},
        "bedrock": {},
    }
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    db = SessionDB(db_path=tmp_path / "state.db")
    with contextlib.redirect_stdout(io.StringIO()):
        agent = AIAgent(
            base_url="https://example.invalid/v1", api_key="test-key", provider="custom",
            model="deepseek-v4.1-flash", enabled_toolsets=[], disabled_toolsets=[],
            quiet_mode=True, skip_memory=True, session_db=db, session_id="s-prune",
        )
    assert agent._config_context_length == 1_000_000
    assert agent.context_compressor.proactive_prune_tokens == 500_000
    assert agent.context_compressor.proactive_prune_rearm_tokens == 0


def test_oneshot_prune_context_length_cache_error_falls_back(monkeypatch):
    from types import SimpleNamespace
    from agent.compression_config import _oneshot_prune_context_length

    def _boom(_model, _base_url):
        raise RuntimeError("cache unreadable")

    monkeypatch.setattr("agent.model_metadata.get_cached_context_length", _boom)
    assert _oneshot_prune_context_length(SimpleNamespace(model="m", base_url="u"), None) is None


def test_real_agent_built_under_source_tool_oneshot_policy_gets_slim_surface_and_prune(monkeypatch, tmp_path):
    import contextlib, io
    from hermes_state import SessionDB
    from run_agent import AIAgent
    from gateway.session_policy import build_policy, policy_scope
    from agent.oneshot_footprint import agent_is_oneshot, is_single_query_session
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    import copy

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["model"] = {"default": "deepseek-v4.1-flash", "provider": "custom", "context_length": 1_000_000}
    cfg["compression"] = dict(cfg.get("compression") or {})
    cfg["compression"]["proactive_prune_tokens"] = 0
    cfg["compression"]["proactive_prune_rearm_tokens"] = 0
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)

    policy_cfg = {
        "model": {"default": "deepseek-v4.1-flash", "provider": "custom", "context_length": 1_000_000},
        "agent": {}, "platform_toolsets": {},
    }
    policy = build_policy(
        {"model": "deepseek-v4.1-flash", "source": "tool", "oneshot": True, "cwd": str(tmp_path),
         "toolsets": ["terminal", "file"]},
        policy_cfg,
    )
    assert policy.source == "tool"
    db = SessionDB(db_path=tmp_path / "state.db")
    with policy_scope(policy), contextlib.redirect_stdout(io.StringIO()):
        agent = AIAgent(
            base_url="https://example.invalid/v1", api_key="test-key", provider="custom",
            model="deepseek-v4.1-flash", enabled_toolsets=["terminal", "file"], disabled_toolsets=[],
            quiet_mode=True, skip_memory=True, skip_context_files=True, session_db=db, session_id="s-slim",
        )
        assert is_single_query_session() is True
        assert agent_is_oneshot(agent) is True

    term = next(t for t in agent.tools if t["function"]["name"] == "terminal")
    assert set(term["function"]["parameters"]["properties"]) == {
        "command", "shell", "workdir", "timeout", "background",
    }
    assert agent.context_compressor.proactive_prune_tokens == 500_000
    assert "clarify" in (getattr(agent, "disabled_toolsets", None) or [])  # one-shot disabled toolset applied
