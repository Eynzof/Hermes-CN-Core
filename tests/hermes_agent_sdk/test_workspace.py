"""Working-directory binding for SDK sessions."""

from __future__ import annotations

import os

import pytest

from hermes_agent_sdk import Session
from hermes_agent_sdk._workspace import bind_workspace
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_hermes_home


def test_bind_workspace_sets_and_restores_session_env(tmp_path):
    from agent.runtime_cwd import scoped_session_cwd
    from tools.terminal_scope import terminal_env

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before = scoped_session_cwd()
    with bind_workspace(str(workspace.resolve())):
        assert scoped_session_cwd() == str(workspace.resolve())
        assert terminal_env("TERMINAL_CWD") == str(workspace.resolve())
    assert scoped_session_cwd() == before
    assert terminal_env("TERMINAL_CWD") != str(workspace.resolve())


def test_session_cwd_resolves_relative_file_tools(sdk_home, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "hello.txt").write_text("hello sdk", encoding="utf-8")
    process_cwd = os.getcwd()
    with FakeLLMServer([ToolCall("read_file", {"path": "hello.txt"}), Text("done")]) as srv:
        write_hermes_home(sdk_home, srv.base_url)
        with Session(
            cwd=workspace,
            enabled_toolsets=["file"],
            skip_memory=True,
            skip_context_files=True,
        ) as session:
            assert session.prompt("read the file") == "done"
        assert os.getcwd() == process_cwd
        tool_messages = [m for m in session.history if m.get("role") == "tool"]
        assert tool_messages and "hello sdk" in str(tool_messages[0].get("content"))


def test_session_rejects_missing_or_non_directory_cwd(tmp_path):
    with pytest.raises(ValueError):
        Session(cwd=tmp_path / "missing")
    file_path = tmp_path / "a.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        Session(cwd=file_path)


def test_sdk_platform_uses_the_coding_posture_in_a_code_workspace(tmp_path):
    from agent import coding_context as cc

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    assert cc.is_coding_context(platform="sdk", cwd=tmp_path, config={}) is True
