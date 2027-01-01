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

``process_manage`` deliberately STAYS in the stock one-shot surface: ``oneshot_terminal_function``
keeps ``background`` among the 5 core terminal parameters, so a one-shot that starts a background
command must still be able to poll, wait on, or kill it. Offline benchmark/CI runs that want the
minimal 5-tool schema surface (no ``process_manage``, ``web_*`` or ``todo_list``) can opt in with
``-t coding-minimal`` (``toolsets.py``), which never starts background processes by default.
"""
from __future__ import annotations

from typing import Any

# Toolsets a one-shot session never gets (``toolsets.session_disabled_toolsets(oneshot=True)``): the toolset is
# the surface gate, so the tool list, the tool_search bridge and delegate children all lose them together.
ONESHOT_DISABLED_TOOLSETS = ("clarify",)

# hermes_defection.md H-2/H-8: the tool-result prune trigger (tokens) a one-shot session arms by
# default. A finite run has no user to interrupt a 65K prompt and no next session to keep the context
# for, and the deterministic prune (agent/context_compressor_prune.py) costs no summarizer call.
ONESHOT_PROACTIVE_PRUNE_TOKENS = 32_000

# hermes_defection.md 2026-12-24, defect 4: the re-arm runway one-shot sessions use instead of a
# trigger-sized one. T30 pruned once (33,022 -> 28,903) and then had to regrow to 55,614 tokens before
# the next prune was allowed, so it made 10 more requests above 30K (peak 40,828; 375,798 tokens =
# 17.3% of the whole run). A one-shot session lives 5-21 requests: rewriting the prefix at 8K of
# regrowth costs far less than replaying a 40K prompt ten times. Interactive sessions keep the
# trigger-sized runway (their prefix cache is the sacred invariant).
ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS = 8_000

# Context window (tokens) at and above which the 32K one-shot prune trigger would rewrite the
# cached prefix repeatedly long before the window is full. Scale the default trigger to half
# the window with a trigger-sized runway (rearm=0) instead of the small-window 32K/8K cadence.
ONESHOT_PRUNE_SCALING_MIN_WINDOW = 200_000


def oneshot_prune_thresholds(context_length: int | None) -> tuple[int, int]:
    """Default ``(proactive_prune_tokens, proactive_prune_rearm_tokens)`` for a one-shot run.

    Small or unknown windows keep 32K/8K; windows >=200K prune at 50% of the window with a
    trigger-sized runway so a 1M-context run does not break its prefix cache at 32K. Explicit
    ``compression.proactive_prune_*`` config always overrides these defaults.
    """
    if isinstance(context_length, int) and not isinstance(context_length, bool) and context_length >= ONESHOT_PRUNE_SCALING_MIN_WINDOW:
        return max(ONESHOT_PROACTIVE_PRUNE_TOKENS, context_length // 2), 0
    return ONESHOT_PROACTIVE_PRUNE_TOKENS, ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS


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
            return bool(getattr(policy, "oneshot", False)) or policy.source == "oneshot"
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
    "skill_view(name) loads one when it adds knowledge you lack.\n"
)

# The stock identity, cut to the same rules without the examples (hermes_defection.md H-5: the
# one-shot prompt is a fixed tax on the first, uncached request; a custom SOUL.md is never swapped).
ONESHOT_AGENT_IDENTITY = (
    "You are Hermes Agent, built by Nous Research. Be direct: finished work is a short report of "
    "what changed, what's verified, what's left — never a replay of the process. No filler, no "
    "restating the request, no narrating tool calls; say so when unsure."
)

# ── One-shot prompt diet (hermes_defection.md H-5) ────────────────────────────────────────────────
# The measured one-shot coding system prompt was 7,472 chars vs 1,724 for the control client: a
# fixed instruction tax paid on the first (uncached, most expensive) request of a run that ends in
# minutes. These are the same rules as the interactive blocks, with the examples and justification
# cut; the interactive prompt keeps the long forms byte-for-byte (prompt-cache prefix).
ONESHOT_TASK_COMPLETION_GUIDANCE = (
    "Verifying ends with a working artifact backed by real tool output, not a description: keep "
    "going past a first failure, try an alternative, never fabricate output."
)

# Compact verification discipline for finite one-shot runs (same rules as the interactive block).
ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE = (
    "# Verification\n"
    "- Contract first: turn each requirement sentence into a check (edge cases: empty input, "
    "explicit close/abort, end-of-input, nested calls, malformed/Unicode/CRLF); reproduce the "
    "failure (red), fix, rerun the check plus the suite.\n"
    "- Never edit a self-written test's expectation to make it pass — re-read the requirement and "
    "fix the code, not the test; never weaken assertions. Claim verification only for a command "
    "you ran this session and saw exit 0; after scripted replacements, re-read or assert the change.\n"
    "- Stateful objects: verify internal state invariants across calls, not just return values."
)

ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE = (
    "# Parallel tool calls\n"
    "Batch independent reads, searches and commands into ONE response — each extra round trip "
    "resends the whole conversation."
)

ONESHOT_CODING_GUIDANCE = (
    "Coding agent in this repository; work through tools, never chat.\n"
    "\n"
    "Converge on the requirement: locate with search_files, read the hits you need (read_file "
    "offset/limit), edit with patch (write_file for a new file), run the narrowest test.\n"
    "\n"
    # hermes_defection.md H-1: the same instance is reused across calls by the hidden tests, so a
    # method that appends to a self.* buffer must start from a clean one — generalising the T11
    # failure (calculate() left 5 postfix tokens behind, prepare() extended them to 10).
    "Stateful classes: a method that fills self.<buffer> resets it first (clear or assign — never "
    "extend a previous call's), and the self-test calls the SAME instance twice (producer then "
    "consumer). Maven: scope runs (-Dtest=Class#method, -pl module). Env vars inline; "
    "terminal(workdir=...) over cd; no commit/push unless asked; never print secrets; cite path:line; prefer "
    "stdlib parsers."
)

# Short shell rules for the one-shot runtime block. Same facts as the long Windows hints in
# agent/prompt_builder.py — keep them in sync when either changes.
ONESHOT_WINDOWS_BASH_SHELL_HINT = (
    "Shell: Git Bash default (`shell='pwsh'` runs PowerShell if installed). In bash use `C:/...` "
    "paths (not `/c/...`) and `.cmd` wrappers (mvn.cmd, npm.cmd)."
)
ONESHOT_WINDOWS_POWERSHELL_SHELL_HINT = (
    "Shell: `terminal` runs PowerShell (`$env:VAR`, `Get-ChildItem`, `Select-String`, `-eq`, "
    "`@{}` splatting, `$LASTEXITCODE` for native exit codes)."
)
ONESHOT_POSIX_SHELL_HINT = "Shell: `terminal` runs bash (POSIX)."


# Replaces PLATFORM_HINTS["cli"] (~350 chars of plain-text/MEDIA boilerplate) in a one-shot CLI run.
ONESHOT_CLI_PLATFORM_HINT = (
    "One-shot CLI run: answer directly, no questions back; plain-text paths."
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
