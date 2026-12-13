"""mcp-stderr.log markers say which process started the server."""

import io

from tools.mcp import transport as mcp_tool


def _header(monkeypatch, argv):
    buf = io.StringIO()
    monkeypatch.setattr(mcp_tool, "_get_mcp_stderr_log", lambda: buf)
    monkeypatch.setattr(mcp_tool.sys, "argv", argv)
    monkeypatch.setattr(mcp_tool.os, "getpid", lambda: 4242)
    mcp_tool._write_stderr_log_header("rea")
    return buf.getvalue()


def test_cli_mcp_runs_are_labelled(monkeypatch):
    text = _header(monkeypatch, ["hermes", "mcp", "test", "rea"])
    assert "starting MCP server 'rea' (pid 4242, cli: hermes mcp test) =====" in text


def test_agent_process_shows_pid_only(monkeypatch):
    text = _header(monkeypatch, ["hermes-agent-cn-runtime", "dashboard"])
    assert "starting MCP server 'rea' (pid 4242) =====" in text
