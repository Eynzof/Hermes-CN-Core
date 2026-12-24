"""What a finite one-shot session (``hermes chat -q`` / ``--oneshot``, ``hermes -z``) does NOT do.

A one-shot run has no later session in its HERMES_HOME to learn for: the process answers one query and
exits. The interactive self-improvement loop is pure overhead there, and a measured one — across 21
one-shot benchmark trajectories the agent authored 7 new skills and patched a bundled one mid-task, 37 of
~215 tool calls were ``skill_view``/``skill_manage``, and skill text was 34% of every tool-result byte fed
back into context. Two rules follow, both keyed on the same session marker the approval gate and the
delegation dispatcher already read (``HERMES_SINGLE_QUERY_SESSION``), so interactive sessions are untouched
(``skill_manage`` itself stays offered: a one-shot may still author skills):

* the ## Skills prompt drops the "record it / patch it / offer to save" coaching and the "load process skills
  even for tasks you already know" push, keeping only "load a skill when it adds knowledge you lack";
* delegation is capped per session (``delegation.oneshot_max_children``): subagents each re-pay a cold
  system prompt and re-explore the repo, and the observed spawns were mostly "independent review of my own
  work" rather than parallel work.

Nobody answers or steers a one-shot either, so it also drops what only an interactive user can use:
``clarify`` (its toolset is disabled for the session), the mid-turn steering briefing in the system prompt,
and ``delegate_task``'s live-control surface (children are joined inside the call, so ``action``
list/steer/stop never has a running child to reach). It also skips the session auto-title call: one-shot
sessions are hidden from every picker, so the title is never shown, and the call is a second paid request
(a second CLI spawn on a process provider).
"""
from __future__ import annotations

from typing import Any

# Toolsets a one-shot session never gets (``toolsets.session_disabled_toolsets(oneshot=True)``): the toolset is
# the surface gate, so the tool list, the tool_search bridge and delegate children all lose them together.
ONESHOT_DISABLED_TOOLSETS = ("clarify",)


def is_single_query_session() -> bool:
    """The finite ``-q`` marker, read through the session env so gateway-bound sessions never see it.

    A gateway-owned ``chat -q`` / ``-z`` session never has that env (only the client process set it): its
    one-shot fact is the frozen launch policy's ``oneshot`` source, a property of the SESSION, not of one
    admission, so the cached agent's tools[] and system prompt stay byte-stable across its turns."""
    try:
        from gateway.session_policy import active_policy
    except ImportError:  # install without the gateway package: no owner-bound session
        pass
    else:
        policy = active_policy()
        if policy is not None:
            return policy.source == "oneshot"
    try:
        from gateway.session_context import get_session_env
    except Exception:
        import os
        get_session_env = os.environ.get
    return str(get_session_env("HERMES_SINGLE_QUERY_SESSION", "") or "") == "1"


ONESHOT_SKILLS_LOAD_GUIDANCE = (
    "## Skills\n"
    "Scan the skills below and load one with skill_view(name) only when it carries domain knowledge you lack "
    "for THIS task (an API, a tool's commands, a project's conventions). Do not load general process skills "
    "(testing, debugging, review methodology) for work you already know how to do.\n"
)

# One-shot CODING sessions list skill NAMES only: the measured trajectory never loaded a skill, and the
# ~2 kB of descriptions is re-paid on the first request of a run that ends minutes later. skill_view
# still returns the full description for any name, so nothing is lost — only the index shrinks.
ONESHOT_SKILLS_NAMES_ONLY_GUIDANCE = (
    "## Skills\n"
    "Names only — call skill_view(name) to load one that adds knowledge you lack.\n"
)

# ── One-shot prompt diet (hermes_defection.md H-5) ────────────────────────────────────────────────
# The measured one-shot coding system prompt was 7,472 chars vs 1,724 for the control client: a
# fixed instruction tax paid on the first (uncached, most expensive) request of a run that ends in
# minutes. These are the same rules as the interactive blocks, with the examples and justification
# cut; the interactive prompt keeps the long forms byte-for-byte (prompt-cache prefix).
ONESHOT_TASK_COMPLETION_GUIDANCE = (
    "# Finishing the job\n"
    "Building, running or verifying ends with a working artifact backed by real tool output, not a "
    "description. Keep going past a stub or a first failure; if a tool fails, try an alternative. "
    "NEVER fabricate output you could not produce."
)

ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE = (
    "# Parallel tool calls\n"
    "Batch independent reads, searches and commands into ONE response — each extra round trip "
    "resends the whole conversation. Serialise only when a call needs an earlier result."
)

ONESHOT_CODING_GUIDANCE = (
    "You are a coding agent in this repository. Work through tools, never chat.\n"
    "\n"
    "Converge: locate with one search_files, read the hit with read_file, then edit it with patch "
    "(or write_file for a new file). After ~6 lookups without an edit, stop searching and act; a "
    "paused search means edit first. Send every needed edit in as few patches as possible, then "
    "run the narrowest test or build and read its output.\n"
    "\n"
    "Prefer stdlib parsers (urllib.parse, json, pathlib) over hand-rolled string splitting. For "
    "stateful classes (stacks, queues, caches), re-call the same instance and assert its internal "
    "state resets. Maven: scope each run (`-Dtest=Class#method` or `-pl module`). Pass env vars "
    "inline and prefer terminal(workdir=...) over `cd`. No commit/push unless asked; never print "
    "secrets. Reference code as `path:line`."
)

# Short shell rules for the one-shot runtime block. Same facts as the long Windows hints in
# agent/prompt_builder.py — keep them in sync when either changes.
ONESHOT_WINDOWS_BASH_SHELL_HINT = (
    "Shell: `terminal` runs Git Bash (POSIX syntax, not PowerShell/cmd). Native tools (git, python, "
    "mvn, npm) need `C:/...` paths — MSYS-style `/c/...` paths and the MSYS temp root fail; call the "
    "`.cmd`/`.bat` wrappers (mvn.cmd, npm.cmd, gradle.bat)."
)
ONESHOT_WINDOWS_POWERSHELL_SHELL_HINT = (
    "Shell: `terminal` runs PowerShell (`$env:VAR`, `Get-ChildItem`, `Select-String`, `-eq`, "
    "`@{}` splatting, `$LASTEXITCODE` for native exit codes)."
)
ONESHOT_POSIX_SHELL_HINT = "Shell: `terminal` runs bash (POSIX)."


# Replaces PLATFORM_HINTS["cli"] (~350 chars of plain-text/MEDIA boilerplate) in a one-shot CLI run.
ONESHOT_CLI_PLATFORM_HINT = (
    "You are running in non-interactive one-shot CLI mode. Write concise, direct output; "
    "state file paths in plain text."
)


def agent_is_oneshot(agent: Any) -> bool:
    """:func:`is_single_query_session`, frozen on *agent* at its first tool build so a later MCP refresh or
    prompt build answers the same even outside the turn's policy scope (tools[] and the prompt stay byte-stable)."""
    cached = getattr(agent, "_oneshot_session", None)
    if not isinstance(cached, bool):
        cached = is_single_query_session()
        agent._oneshot_session = cached
    return cached


def joined_delegate_tool_schemas(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*tools* with ``delegate_task`` swapped for its joined variant (no live-control parameters).
    Used by one-shot sessions AND gateway sessions that join their delegations in-turn."""
    from tools.delegate_tool import oneshot_delegate_function
    return [
        {**tool, "function": oneshot_delegate_function(tool["function"])}
        if (tool.get("function") or {}).get("name") == "delegate_task" else tool
        for tool in tools
    ]


def oneshot_tool_schemas(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*tools* as a one-shot session carries them: joined ``delegate_task`` plus the slim
    ``terminal`` schema (core coding params only — daemon/PTY params stay accepted via compat_args)."""
    from tools.terminal_tool import oneshot_terminal_function
    tools = joined_delegate_tool_schemas(tools)
    return [
        {**tool, "function": oneshot_terminal_function(tool["function"])}
        if (tool.get("function") or {}).get("name") == "terminal" else tool
        for tool in tools
    ]
