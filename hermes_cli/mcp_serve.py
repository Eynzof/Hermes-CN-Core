"""Profile-scoped MCP tools. Only an explicit --allow-ask may launch an agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.mcp_config import redact_mcp_probe_text
from hermes_cli.profiles import get_active_profile_name
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_constants import get_bundled_skills_dir, get_hermes_home
from sqlite_support import read_only_db_uri

# Mask whole cookies and quoted assignments before the generic redactor can split
# their values. Also cover short tokens below its length threshold.
_COOKIE = re.compile(r"""(?i)\b(?:set-)?cookie["']?\s*[:=][^\r\n]*""")
_SECRET = re.compile(
    r"""(?i)\b((?:[\w-]+[_-])?(?:api[_ -]?key|token|password|secret))\b["']?\s*[:=]\s*"""
    r"""(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;]+)"""
)


def _clean(value: str, size: int = 512) -> str:
    masked = _SECRET.sub(r"\1=***", _COOKIE.sub("cookie=***", value))
    return redact_mcp_probe_text(masked)[:size]


def _limit(value: int) -> int:
    return max(1, min(50, value))


def _version() -> str:
    try:
        return metadata.version("hermes-agent")
    except metadata.PackageNotFoundError:
        from hermes_cli import __version__  # the frozen runtime ships an install stamp
        return __version__


def _model() -> str:
    model = load_user_config_effective(backup=False).get("model")
    if isinstance(model, str):
        return _clean(model)
    if not isinstance(model, dict):
        return ""
    parts = (model.get("provider"), model.get("default"))
    return _clean("/".join(part for part in parts if isinstance(part, str) and part))


def _read_rows(sql: str, *params) -> list[sqlite3.Row]:
    # The general SessionDB reader also initializes the home and config backups.
    # Use the tracked read-only connection shared by other offline CLI probes.
    home = get_hermes_home().resolve()
    path = home / "state.db"
    if not path.is_file() or path.resolve().parent != home:
        return []
    try:
        with contextlib.closing(connect_tracked(read_only_db_uri(path), uri=True,
                                               tracking_path=path, timeout=0.5)) as db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + 2
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            return db.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _history(query: str, limit: int) -> list[dict]:
    # Only searchable conversation text and summaries, never system prompts,
    # reasoning, tool output or credentials in session metadata.
    rows = _read_rows("""
        SELECT m.session_id, m.content
        FROM messages m JOIN sessions s ON s.id = m.session_id
        WHERE s.hidden = 0 AND m.active = 1 AND m.display_kind IS NOT 'hidden'
          AND (m.role IN ('user', 'assistant') OR m._compressed_summary = 1)
          AND instr(lower(m.content), lower(?))
        ORDER BY m.id DESC LIMIT ?
    """, query, limit)
    if len(rows) < limit:
        rows.extend(_read_rows("""
            SELECT id, title FROM sessions WHERE hidden = 0 AND instr(lower(title), lower(?))
            ORDER BY COALESCE(last_activity_at, started_at) DESC LIMIT ?
        """, query, limit - len(rows)))
    return [{"source": "state.db", "session_id": _clean(sid), "text": _clean(text)} for sid, text in rows]


def _notes(query: str) -> Iterator[dict]:
    home = get_hermes_home()
    for directory in (home / "memories", home):
        for name in ("MEMORY.md", "USER.md"):
            path = directory / name
            if not path.is_file() or not path.resolve().is_relative_to(home.resolve()):
                continue
            try:
                with path.open(encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        if query in line.casefold():
                            yield {"source": name, "text": _clean(line.strip())}
            except OSError:
                continue


def _skills() -> Iterator[tuple[str, str, str, str]]:
    from agent.skill_utils import is_required_skill, iter_skill_index_files, parse_frontmatter
    from hermes_cli._startup_fast import project_root_str
    from tools.skills_sync import NO_BUNDLED_SKILLS_MARKER, _read_manifest

    home = get_hermes_home()
    bundled = get_bundled_skills_dir(Path(project_root_str()) / "skills")
    installed = _read_manifest()
    essentials_only = (home / NO_BUNDLED_SKILLS_MARKER).exists()
    seen = set()
    for root in (home / "skills", bundled):
        for path in iter_skill_index_files(root, "SKILL.md"):
            if not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                with path.open(encoding="utf-8", errors="replace") as stream:
                    meta, _ = parse_frontmatter(stream.read(8192))
            except OSError:
                continue
            name = meta.get("name") or path.parent.name
            if not isinstance(name, str) or name in seen:
                continue
            if root == bundled and essentials_only and not is_required_skill(name):
                continue
            seen.add(name)
            parts = path.relative_to(root).parts
            category = meta.get("category") or (parts[0] if len(parts) > 2 else "")
            source = "builtin" if root == bundled or name in installed else "user"
            yield name, str(meta.get("description") or ""), str(category), source


@dataclass(frozen=True)
class HermesTools:
    read_only: bool = True

    @property
    def mode(self) -> str:
        return "read_only" if self.read_only else "allow_ask"

    def exposed(self) -> dict[str, Callable]:
        methods: dict[str, Callable] = {
            "hermes_status": self.hermes_status,
            "hermes_memory_search": self.hermes_memory_search,
            "hermes_skills_list": self.hermes_skills_list,
            "hermes_sessions_list": self.hermes_sessions_list,
        }
        if not self.read_only:
            methods["hermes_ask"] = self.hermes_ask
        return methods

    def hermes_status(self) -> dict:
        """Show the current profile, primary model, gateway liveness and access mode."""
        from gateway.status import live_gateway_pid_for_home

        home = get_hermes_home().resolve()
        return {"version": _version(), "profile": get_active_profile_name(), "hermes_home": str(home),
                "model": _model(), "mode": self.mode, "gateway_running": live_gateway_pid_for_home(home) is not None}

    def hermes_memory_search(self, query: str, limit: int = 10) -> list[dict]:
        """Find matching notes, conversation titles and history snippets (1–50 results)."""
        from itertools import islice

        if not query.strip():
            return []
        limit = _limit(limit)
        rows = list(islice(_notes(query.strip().casefold()), limit))
        if len(rows) < limit:
            rows.extend(_history(query.strip(), limit - len(rows)))
        return rows

    def hermes_skills_list(self, category: str = "", query: str = "") -> list[dict]:
        """List up to 200 installed or bundled skills, optionally filtering by category and text."""
        from hermes_cli.skills_config import get_disabled_skills

        disabled = get_disabled_skills(load_user_config_effective(backup=False))
        rows = []
        for name, description, group, source in _skills():
            if category and category.casefold() != group.casefold():
                continue
            if query and query.casefold() not in f"{name} {description}".casefold():
                continue
            rows.append({"name": _clean(name), "description": _clean(description), "category": _clean(group),
                         "enabled": name not in disabled, "source": source})
            if len(rows) == 200:
                break
        return rows

    def hermes_sessions_list(self, limit: int = 20, query: str = "") -> list[dict]:
        """List recent sessions by last activity (1–50 results), optionally matching text."""
        rows = _read_rows("""
            SELECT id, title, source, COALESCE(last_activity_at, started_at) AS updated_at, message_count
            FROM sessions WHERE hidden = 0 AND archived = 0
              AND (? = '' OR instr(lower(title), lower(?)) OR instr(lower(id), lower(?)))
            ORDER BY updated_at DESC, started_at DESC LIMIT ?
        """, query, query, query, _limit(limit))
        return [{"id": _clean(sid), "title": _clean(title or ""), "source": _clean(source),
                 "updated_at": updated, "message_count": count} for sid, title, source, updated, count in rows]

    def hermes_ask(self, prompt: str, session_id: str = "", timeout_seconds: int = 120) -> dict:
        """Run one non-interactive agent task, optionally resuming a session. Timeout is 5–300 seconds."""
        from tools.runtime_compat import hermes_cli_argv

        def failure(message):
            return {"ok": False, "reply": "", "session_id": _clean(session_id), "error": message}

        if self.read_only:
            return failure("Read-only mode. Start with --allow-ask to run agent tasks.")
        if not prompt.strip():
            return failure("A non-empty prompt is required.")
        timeout = min(300, max(5, timeout_seconds))
        profile = get_active_profile_name()
        command = hermes_cli_argv("--profile", profile, "chat", "--cli", "--quiet", "--oneshot",
                                  "--query-file", "-", "--no-restore-cwd", "--run-budget", str(timeout))
        if session_id:
            command.append(f"--resume={session_id}")
        env = dict(os.environ, HERMES_HOME=str(get_hermes_home()), HERMES_PROFILE_NAME=profile,
                   HERMES_PROFILE=profile, HERMES_SINGLE_QUERY_SESSION="1", HERMES_YOLO_MODE="0",
                   HERMES_INTERACTIVE="0", PYTHONIOENCODING="utf-8")
        try:
            # cli_single_query writes only the reply to stdout and a session_id line to stderr.
            # The child gets a private pipe ending in EOF, never the client's JSON-RPC stream.
            result = subprocess.run(command, input=prompt, capture_output=True, timeout=timeout, env=env,
                                    encoding="utf-8", errors="replace", check=False)
        except subprocess.TimeoutExpired:
            return failure(f"Agent timed out after {timeout} seconds.")
        except (OSError, ValueError, subprocess.SubprocessError):
            return failure("Could not start the agent.")
        if result.returncode or not result.stdout.strip():
            return failure(f"Agent returned no successful reply (exit {result.returncode}).")
        ids = re.findall(r"(?m)^session_id: (\S+)\s*$", result.stderr)
        return {"ok": True, "reply": _clean(result.stdout.strip(), 32768),
                "session_id": _clean(ids[-1] if ids else session_id)}


def _server(name, methods):
    from mcp import types
    from mcp.server import Server
    from pydantic import TypeAdapter, ValidationError

    # One signature governs both the advertised schema and strict argument validation.
    adapters = {key: TypeAdapter(method) for key, method in methods.items()}
    tools = [types.Tool(name=key, description=methods[key].__doc__, input_schema=adapter.json_schema())
             for key, adapter in adapters.items()]

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    def result(data):
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
                                    is_error=isinstance(data, dict) and data.get("ok") is False)

    async def call_tool(ctx, params):
        adapter = adapters.get(params.name)
        if adapter is None:
            error = "Read-only mode. Use --allow-ask to enable hermes_ask." if params.name == "hermes_ask" else "Unknown tool."
            return result({"ok": False, "error": error})
        try:
            return result(await asyncio.to_thread(adapter.validate_python, params.arguments or {}, strict=True))
        except ValidationError:
            return result({"ok": False, "error": "Invalid tool arguments."})
        except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- never export raw exceptions to clients
            return result({"ok": False, "error": "Could not run the Hermes tool."})

    return Server(name, version=_version(), on_list_tools=list_tools, on_call_tool=call_tool)


async def _run(server):
    from mcp import stdio_server

    # SDK 2.x diverts stdout and stdin at descriptor level for the lifetime of this context.
    async with stdio_server() as (reader, writer):
        with contextlib.redirect_stdout(sys.stderr):
            await server.run(reader, writer, server.create_initialization_options())


def serve(args) -> int:
    """Reserve stdout for a single check result or for SDK frames, including during imports."""
    tools = HermesTools(read_only=args.read_only)
    methods = tools.exposed()
    output = sys.stdout
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with contextlib.redirect_stdout(sys.stderr):
                try:
                    sdk = metadata.version("mcp")
                    server = _server(args.name, methods)
                except ImportError:
                    error = {"ok": False, "error": "The MCP SDK is unavailable. Install the Hermes mcp extra."}
                    print(json.dumps(error), file=output if args.check else sys.stderr)
                    return 1
                if args.check:
                    check = {"ok": True, "protocol": "mcp", "sdkVersion": sdk, "mode": tools.mode,
                             "profile": get_active_profile_name(), "hermesHome": str(get_hermes_home().resolve()),
                             "tools": list(methods)}
                    print(json.dumps(check), file=output)
                    return 0
            asyncio.run(_run(server))
    finally:
        logging.disable(previous)
    return 0
