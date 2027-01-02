"""Local and gateway /browser resume|reconcile|rearm slash commands."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cli import HermesCLI
from hermes_cli.cli_commands_session_tools import _t


class _Conn:
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply or {"connected": True, "messages": ["Host action done."]}

    def call(self, method, **params):
        self.calls.append((method, params))
        return self.reply if isinstance(self.reply, dict) else self.reply(params)


def _cli(monkeypatch, conn):
    monkeypatch.setattr("hermes_cli.gateway_side.connection_for", lambda cli: conn)
    cli = HermesCLI.__new__(HermesCLI)
    cli.session_id = "cli-sess-1"
    cli.agent = SimpleNamespace(_checkpoint_mgr=None)
    return cli


def test_gateway_slash_resume_reconcile_rearm_forward_params_without_status_fallthrough(monkeypatch, capsys):
    conn = _Conn()
    cli = _cli(monkeypatch, conn)
    assert cli.process_command("/browser resume --task-id t-1 --session bsess") is True
    method, params = conn.calls[-1]
    assert method == "browser.manage" and params["action"] == "resume"
    assert params["task_id"] == "t-1" and params["session"] == "bsess" and params["session_id"] == "cli-sess-1"
    out = capsys.readouterr().out
    assert "Host action done." in out
    assert _t("browser.status_gateway_default") not in out

    cli.process_command("/browser reconcile --work-id order-7")
    _, p2 = conn.calls[-1]
    assert p2["action"] == "reconcile" and p2["work_id"] == "order-7"
    assert _t("browser.status_gateway_default") not in capsys.readouterr().out

    cli.process_command("/browser reconcile --all")
    _, p3 = conn.calls[-1]
    assert p3["action"] == "reconcile" and p3.get("all_matching") is True

    cli.process_command("/browser rearm http://127.0.0.1:9222")
    _, p4 = conn.calls[-1]
    assert p4["action"] == "rearm" and p4.get("url") == "http://127.0.0.1:9222"


def test_local_slash_resume_uses_host_recovery_function(monkeypatch, capsys, tmp_path):
    cli = _cli(monkeypatch, None)
    calls = []

    def fake_resume(owning_home=None, session_id=None, task_id=None, session=None, all_matching=False):
        calls.append({"home": owning_home, "session_id": session_id, "task_id": task_id})
        return {"ok": True, "messages": ["Local resume ok"]}

    monkeypatch.setattr("tools.browser_use_flow_recovery.resume_handoff", fake_resume)
    cli.process_command("/browser resume --task-id local-task-1")
    assert len(calls) == 1 and calls[0]["task_id"] == "local-task-1"
    assert "Local resume ok" in capsys.readouterr().out


def test_browser_usage_includes_new_subcommands(monkeypatch, capsys):
    conn = _Conn()
    cli = _cli(monkeypatch, conn)
    cli.process_command("/browser unknownsub")
    out = capsys.readouterr().out
    assert "resume" in out and "reconcile" in out and "connect" in out
    assert _t("browser.usage_resume").startswith("resume") and _t("browser.usage_reconcile").startswith("reconcile")
    assert "usage_resume" not in _t("browser.usage_resume")
    assert [c for c in conn.calls if c[0] == "browser.manage"] == []
