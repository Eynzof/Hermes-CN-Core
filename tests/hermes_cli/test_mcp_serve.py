"""Offline contracts for the Hermes stdio server, including the actual CLI and SDK."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from importlib.metadata import version
from unittest.mock import patch

import pytest

from hermes_cli.subcommands.mcp import build_mcp_parser

READ_TOOLS = ["hermes_status", "hermes_memory_search", "hermes_skills_list", "hermes_sessions_list"]
SECRET = "private-credential-do-not-display"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "sandbox"
    path.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(path))
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    monkeypatch.setenv("HERMES_REDACT_SECRETS", "false")
    return path


def _command(*args, prelude=""):
    entry = ["-m", "hermes_cli.main"]
    if prelude:
        entry = ["-c", prelude + "\nimport runpy; runpy.run_module('hermes_cli.main', run_name='__main__')"]
    return [sys.executable, *entry, "mcp", "serve", *args]


@pytest.mark.parametrize(("flags", "read_only"), [([], True), (["--read-only"], True), (["--allow-ask"], False)])
def test_access_is_an_explicit_opt_in(flags, read_only):
    parser = argparse.ArgumentParser()
    build_mcp_parser(parser.add_subparsers(), cmd_mcp=lambda args: None)
    assert parser.parse_args(["mcp", "serve", *flags]).read_only is read_only
    with pytest.raises(SystemExit, match="2"):
        parser.parse_args(["mcp", "serve", "--allow-ask", "--read-only"])
    with pytest.raises(SystemExit, match="2"):
        parser.parse_args(["mcp", "serve", "--allow"])


@pytest.mark.parametrize(("flags", "mode"), [([], "read_only"), (["--allow-ask"], "allow_ask")])
def test_check_does_not_wait_for_stdin_or_touch_profile(home, flags, mode):
    profile = home / "profiles" / "work"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("model: demo\n", encoding="utf-8")
    initial = set(home.rglob("*"))
    # Keep stdin open until exit. A check which accidentally starts the server times out.
    with subprocess.Popen(_command("--profile", "Work", "--check", *flags), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            process.wait(timeout=20)
        finally:
            if process.poll() is None:
                process.kill()
        stdout, stderr = process.communicate()
    assert process.returncode == 0, stderr
    assert len(stdout.splitlines()) == 1
    assert json.loads(stdout) == {
        "ok": True, "protocol": "mcp", "sdkVersion": version("mcp"), "mode": mode,
        "profile": "work", "hermesHome": str(profile.resolve()),
        "tools": READ_TOOLS + (["hermes_ask"] if flags else []),
    }
    assert set(home.rglob("*")) == initial


def test_check_reports_missing_sdk_without_installing(home):
    result = subprocess.run(_command("--check", prelude="import sys; sys.modules['mcp'] = None"),
                            capture_output=True, timeout=20, check=False)
    assert result.returncode != 0
    assert len(result.stdout.splitlines()) == 1
    error = json.loads(result.stdout)
    assert error["ok"] is False and "mcp" in error["error"].lower()


def test_bad_profile_never_falls_back(home):
    result = subprocess.run(_command("--profile", "../escape", "--check"), capture_output=True, timeout=20, check=False)
    assert result.returncode != 0
    assert not result.stdout or json.loads(result.stdout)["ok"] is False


def test_legacy_tools_mode_points_to_plugin_on_stderr_only(home):
    """The early dispatcher must reject legacy plugin clients, even with --allow-ask."""
    result = subprocess.run(_command("--allow-ask", "--tools"), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=20, check=False)
    assert result.returncode == 2 and result.stdout == b""
    assert b"hermes mcp-serve" in result.stderr and b"plugins install mcp-serve" in result.stderr
    assert not (home / "plugins" / "mcp-serve").exists()


# Only the one-shot chat child is replaced. Everything up to subprocess.run, including
# argparse, profile selection, SDK dispatch and the stdio transport, runs in the server.
_FAKE_CHILD = """
import json, logging, subprocess, sys, warnings
real_run = subprocess.run
def fake_chat(cmd, *args, **kwargs):
    if isinstance(cmd, list) and '--query-file' in cmd:
        print('incidental print')
        logging.getLogger('noisy').warning('incidental log')
        warnings.warn('incidental warning')
        return subprocess.CompletedProcess(cmd, 0, 'offline reply', 'session_id: resumed-42')
    return real_run(cmd, *args, **kwargs)
logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)
logging.getLogger('noisy').addHandler(logging.StreamHandler(sys.stdout))
subprocess.run = fake_chat
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_ask", [False, True])
async def test_stdio_handshake_and_calls(home, allow_ask):
    flags = ["--allow-ask"] if allow_ask else []
    (home / "config.yaml").write_text(
        f"model:\n  provider: example\n  default: demo\n  api_key: {SECRET}\n  token: {SECRET}\n",
        encoding="utf-8",
    )
    command = _command("--name", "desktop", *flags, prelude=_FAKE_CHILD if allow_ask else "")
    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    assert proc.stdin and proc.stdout and proc.stderr
    stdin, stdout, stderr_pipe = proc.stdin, proc.stdout, proc.stderr

    async def request(method, params, number=None):
        frame = {"jsonrpc": "2.0", "method": method, "params": params}
        if number is not None:
            frame["id"] = number
        stdin.write(json.dumps(frame).encode() + b"\n")
        await stdin.drain()
        if number is None:
            return
        line = await asyncio.wait_for(stdout.readline(), timeout=20)
        assert line, await stderr_pipe.read()
        message = json.loads(line)
        assert message["jsonrpc"] == "2.0" and message["id"] == number
        assert SECRET not in str(message)
        return message["result"]

    try:
        init = await request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                            "clientInfo": {"name": "offline", "version": "1"}}, 1)
        assert init["serverInfo"]["name"] == "desktop"
        await request("notifications/initialized", {})
        listing = await request("tools/list", {}, 2)
        schemas = {tool["name"]: tool["inputSchema"] for tool in listing["tools"]}
        assert list(schemas) == READ_TOOLS + (["hermes_ask"] if allow_ask else [])
        assert schemas["hermes_memory_search"]["required"] == ["query"]
        assert schemas["hermes_sessions_list"]["properties"]["limit"]["default"] == 20
        status = await request("tools/call", {"name": "hermes_status", "arguments": {}}, 3)
        data = json.loads(status["content"][0]["text"])
        assert data["version"] and data["model"] == "example/demo"
        assert data["profile"] == "default" and data["hermes_home"] == str(home.resolve())
        assert data["gateway_running"] is False
        assert data["mode"] == ("allow_ask" if allow_ask else "read_only")
        answer = await request("tools/call", {"name": "hermes_ask", "arguments": {"prompt": "hello"}}, 4)
        if allow_ask:
            assert schemas["hermes_ask"]["properties"]["timeout_seconds"]["default"] == 120
            assert json.loads(answer["content"][0]["text"]) == {
                "ok": True, "reply": "offline reply", "session_id": "resumed-42",
            }
        else:
            assert answer["isError"] and "--allow-ask" in answer["content"][0]["text"]
        invalid = await request("tools/call", {"name": "hermes_status", "arguments": {"read_only": False}}, 5)
        assert invalid["isError"]
        stdin.close()
        rest, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        assert proc.returncode == 0, stderr
        assert rest == b""
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def test_missing_data_stays_missing(home):
    from hermes_cli.mcp_serve import HermesTools

    tools = HermesTools()
    assert tools.hermes_sessions_list() == []
    assert tools.hermes_memory_search("none") == []
    assert not (home / "state.db").exists()
    assert not (home / "memories").exists()


def test_read_only_memory_sessions_and_redaction(home):
    from hermes_cli.mcp_serve import HermesTools
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    notes = home / "memories"
    notes.mkdir()
    (notes / "MEMORY.md").write_text(f"Project api_key={SECRET}\n" + "Project " + "x" * 8000, encoding="utf-8")
    (notes / "USER.md").write_text(f"PROJECT Cookie: sid={SECRET}\nOther note", encoding="utf-8")
    with open_persistence(profile_scope(home=home)) as store:
        for i in range(52):
            seed_session(store, f"old-{i}", "cli", title=f"Earlier {i}")
        seed_session(store, "recent", "cli", title=f"Project token={SECRET}", system_prompt=SECRET)
        seed_messages(store, "recent", {"role": "user", "content": "Project history"},
                      {"role": "assistant", "content": f"Milestone Authorization: Bearer {SECRET}",
                       "_compressed_summary": True})

    tools = HermesTools()
    before = (home / "state.db").stat().st_mtime_ns
    sessions = tools.hermes_sessions_list(limit=0)
    assert len(sessions) == 1
    row = sessions[0]
    assert set(row) == {"id", "title", "source", "updated_at", "message_count"}
    assert row["id"] == "recent" and row["source"] == "cli"
    assert row["message_count"] == 2 and row["updated_at"] > 0
    assert SECRET not in str(row)
    assert len(tools.hermes_sessions_list(limit=200)) == 50
    assert tools.hermes_sessions_list(query="project") == sessions
    assert tools.hermes_sessions_list(query="no such title") == []
    hits = tools.hermes_memory_search("project")
    assert {"MEMORY.md", "USER.md", "state.db"} <= {hit["source"] for hit in hits}
    assert SECRET not in str(hits) and "Other note" not in str(hits)
    assert all(len(hit["text"]) <= 512 for hit in hits)
    summary = tools.hermes_memory_search("Milestone")
    assert any("Milestone" in hit["text"] and hit["session_id"] == "recent" for hit in summary)
    assert SECRET not in str(summary)
    assert len(tools.hermes_memory_search("project", -10)) == 1
    (notes / "MEMORY.md").write_text("match\n" * 60, encoding="utf-8")
    assert len(tools.hermes_memory_search("match", 90)) == 50
    assert (home / "state.db").stat().st_mtime_ns == before


def test_skills_include_disabled_and_bundled_without_syncing(home, tmp_path, monkeypatch):
    from hermes_cli.mcp_serve import HermesTools

    bundled = tmp_path / "bundled"
    monkeypatch.setenv("HERMES_BUNDLED_SKILLS", str(bundled))
    for root, category, name in [(home / "skills", "writing", "revise"), (bundled, "coding", "review")]:
        skill = root / category / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: Check token={SECRET}\n---\n{SECRET}", encoding="utf-8")
    (home / "config.yaml").write_text("skills:\n  disabled: [revise]\n", encoding="utf-8")
    tools = HermesTools()
    rows = tools.hermes_skills_list(query="CHECK")
    assert {(r["name"], r["enabled"], r["source"]) for r in rows} == {
        ("revise", False, "user"), ("review", True, "builtin"),
    }
    assert SECRET not in str(rows)
    assert [r["name"] for r in tools.hermes_skills_list(category="WRITING", query="rev")] == ["revise"]
    assert not (home / "skills" / "coding").exists()


@pytest.mark.parametrize(("timeout", "expected"), [(1, 5), (120, 120), (900, 300)])
def test_ask_uses_isolated_single_query(home, monkeypatch, timeout, expected):
    from hermes_cli.mcp_serve import HermesTools

    monkeypatch.setenv("HERMES_YOLO_MODE", "1")
    prompt = "--profile another\n你好"
    with patch("hermes_cli.mcp_serve.subprocess.run") as runner:
        runner.return_value = subprocess.CompletedProcess([], 0, f"done token={SECRET}", "session_id: continued")
        result = HermesTools(read_only=False).hermes_ask(prompt, "existing", timeout)
    assert result["ok"] and result["session_id"] == "continued" and "done" in result["reply"]
    assert SECRET not in str(result)
    runner.assert_called_once()
    command, options = runner.call_args.args[0], runner.call_args.kwargs
    assert "chat" in command and "--quiet" in command and "--oneshot" in command
    assert command[command.index("--query-file") + 1] == "-"
    assert "--resume=existing" in command and prompt not in command and "--yolo" not in command
    assert options["input"] == prompt and options["timeout"] == expected and options["capture_output"]
    assert options["env"]["HERMES_HOME"] == str(home)
    assert options["env"]["HERMES_SINGLE_QUERY_SESSION"] == "1"
    assert options["env"].get("HERMES_YOLO_MODE") != "1"


def test_ask_rejects_before_running_and_handles_failures(home):
    from hermes_cli.mcp_serve import HermesTools

    with patch("hermes_cli.mcp_serve.subprocess.run") as runner:
        assert not HermesTools().hermes_ask("forced")["ok"]
        tools = HermesTools(read_only=False)
        assert not tools.hermes_ask("  ")["ok"]
        runner.assert_not_called()
        runner.side_effect = subprocess.TimeoutExpired("chat", 5)
        timeout = tools.hermes_ask("demo", "previous")
        assert not timeout["ok"] and "timed out" in timeout["error"]
        assert timeout["session_id"] == "previous" and timeout["reply"] == ""
        runner.side_effect = OSError(SECRET)
        assert SECRET not in str(tools.hermes_ask("demo"))
        runner.side_effect = None
        runner.return_value = subprocess.CompletedProcess([], 1, SECRET, SECRET)
        failure = tools.hermes_ask("demo")
        assert not failure["ok"] and failure["error"] and SECRET not in str(failure)


def test_store_reads_do_not_initialize_the_home(home, tmp_path, monkeypatch):
    """Even an existing database must not trigger home setup, config backups or migration."""
    from shutil import copyfile

    from hermes_cli.mcp_serve import HermesTools
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    seed = tmp_path / "seed"
    seed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(seed))
    with open_persistence(profile_scope(home=seed)) as store:
        seed_session(store, "s1", "cli", title="Memo")
        seed_messages(store, "s1", {"role": "user", "content": "A memo"})
    monkeypatch.setenv("HERMES_HOME", str(home))
    copyfile(seed / "state.db", home / "state.db")
    (home / "config.yaml").write_text("model: demo\n", encoding="utf-8")
    initial = set(home.iterdir())
    tools = HermesTools()
    assert tools.hermes_sessions_list()[0]["id"] == "s1"
    assert tools.hermes_memory_search("memo")
    assert tools.hermes_status()["model"] == "demo"
    # SQLite may own WAL sidecars when a writer uses WAL mode.
    assert {p for p in home.iterdir() if p.name not in {"state.db-wal", "state.db-shm"}} == initial


def test_notes_mask_whole_credentials_before_truncation(home):
    from hermes_cli.mcp_serve import HermesTools

    (home / "MEMORY.md").write_text(
        f'example password="two {SECRET}"\nexample Cookie: first; other={SECRET}\n'
        'example token=short\nexample api_token=small\n', encoding="utf-8",
    )
    hits = HermesTools().hermes_memory_search("example")
    assert len(hits) == 4
    for value in (SECRET, "short", "small"):
        assert value not in str(hits)


def test_skills_cap_and_notes_stay_in_profile(home, tmp_path):
    from hermes_cli.mcp_serve import HermesTools

    outside = tmp_path / "other-profile.md"
    outside.write_text(SECRET, encoding="utf-8")
    (home / "USER.md").symlink_to(outside)
    assert HermesTools().hermes_memory_search("private") == []
    rows = ((str(i), "demo", "", "user") for i in range(300))
    with patch("hermes_cli.mcp_serve._skills", return_value=rows):
        assert len(HermesTools().hermes_skills_list()) == 200
