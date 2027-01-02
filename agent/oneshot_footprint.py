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
    "Batch independent reads, searches, edits, and commands into ONE response — each extra round trip "
    "resends the whole conversation."
)

ONESHOT_CODING_GUIDANCE = (
    "Coding agent in this repo; work through tools, never chat.\n"
    "\n"
    "Converge from local files/tests (no external search): locate with search_files, "
    "read hits (read_file offset/limit), edit with patch (write_file for new files; read existing stubs first), "
    "run the narrowest test.\n"
    "\n"
    # hermes_defection.md H-1: the same instance is reused across calls by the hidden tests, so a
    # method that appends to a self.* buffer must start from a clean one — generalising the T11
    # failure (calculate() left 5 postfix tokens behind, prepare() extended them to 10).
    "Stateful classes: a method filling self.<buffer> resets it first (clear/assign — never "
    "extend a previous call's), and self-test the SAME instance twice (producer then consumer). "
    "Maven: -Dtest=Class#method -pl module. Inline env vars; terminal(workdir=...) over cd; "
    "no commit/push unless asked; never print secrets; cite path:line; prefer stdlib parsers."
)

# Compact one-shot counterparts for the model-gated enforcement & execution-discipline blocks.
# Real DeepSeek/GPT/Qwen/Gemini runs matched BOTH gates and paid ~4.7K chars of interactive XML
# rules duplicating ONESHOT_TASK_COMPLETION_GUIDANCE / ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE.
ONESHOT_TOOL_USE_ENFORCEMENT_GUIDANCE = (
    "# Tool-use enforcement\n"
    "Call tools directly — never describe actions instead of executing them or claim outputs "
    "you did not observe in this session."
)

ONESHOT_EXECUTION_GUIDANCE = (
    "# Execution discipline\n"
    "Act autonomously without asking clarifying questions; read files/state before acting, "
    "verify final state with real tool output (and re-check counts/totals when responses report "
    "them), preserve required identifiers/URLs/codes verbatim, and surface real blockers or "
    "missing context instead of guessing."
)

# Wire compaction for oversized plain-text reasoning_content in one-shot runs.
# Keeps the latest assistant turn (age=0) verbatim so active working memory never breaks between
# consecutive turns; compacts older turns (age>=1) deterministically once when reasoning exceeds
# trigger_chars and savings justify re-prefilling that turn's tool_calls payload (tc_ratio).
ONESHOT_REPLAY_REASONING_TRIGGER_CHARS = 8_000
ONESHOT_REPLAY_REASONING_HEAD_CHARS = 400
ONESHOT_REPLAY_REASONING_TAIL_CHARS = 1_000
ONESHOT_REPLAY_REASONING_MIN_TC_RATIO = 0.5
_ONESHOT_REASONING_COMPACT_MARKER = "\n[...reasoning compacted...]\n"


def compact_oneshot_reasoning(
    text: str,
    *,
    trigger_chars: int = ONESHOT_REPLAY_REASONING_TRIGGER_CHARS,
    head_chars: int = ONESHOT_REPLAY_REASONING_HEAD_CHARS,
    tail_chars: int = ONESHOT_REPLAY_REASONING_TAIL_CHARS,
) -> str:
    """Deterministically compact oversized plain-text reasoning for one-shot wire replay.

    Keeps the opening plan (head) and closing decisions right before tool calls (tail).
    Pure function of *text*, so every replay at age>=1 produces identical bytes.
    """
    if not isinstance(text, str) or len(text) <= trigger_chars:
        return text
    if head_chars + tail_chars + len(_ONESHOT_REASONING_COMPACT_MARKER) >= len(text):
        return text
    head = text[:head_chars]
    cut_h = max(head.rfind("\n"), head.rfind(" "))
    if cut_h >= head_chars // 2:
        head = head[:cut_h]
    tail = text[-tail_chars:]
    cut_t = tail.find("\n")
    if cut_t < 0 or cut_t > tail_chars // 3:
        cut_t = tail.find(" ")
    if 0 <= cut_t <= tail_chars // 3:
        tail = tail[cut_t + 1:]
    return f"{head.rstrip()}{_ONESHOT_REASONING_COMPACT_MARKER}{tail.lstrip()}"


def _tool_call_args_chars(msg: dict[str, Any]) -> int:
    total = 0
    for tc in msg.get("tool_calls") or ():
        if isinstance(tc, dict):
            fn = tc.get("function")
            if isinstance(fn, dict):
                args = fn.get("arguments")
                if isinstance(args, str):
                    total += len(args)
    return total


def compact_oneshot_wire_reasoning(
    source_msg: dict[str, Any],
    api_msg: dict[str, Any],
    *,
    is_latest_assistant: bool = False,
) -> None:
    """Compact oversized plain-text reasoning on an aged assistant wire copy in one-shot runs.

    Never touches persisted history, signed/encrypted ``reasoning_details``, or the latest
    assistant turn (``is_latest_assistant=True``) so immediate working memory stays intact.
    Skips compaction if the reasoning bytes freed are smaller than half of the same turn's
    ``tool_calls`` arguments (avoids busting KV cache on large write_file turns for tiny gains).
    """
    if (
        is_latest_assistant
        or api_msg.get("role") != "assistant"
        or source_msg.get("reasoning_details")
        or api_msg.get("reasoning_details")
    ):
        return
    tc_chars = _tool_call_args_chars(api_msg)
    min_saved = int(tc_chars * ONESHOT_REPLAY_REASONING_MIN_TC_RATIO)
    compacted_len: int | None = None
    for key in ("reasoning_content", "reasoning"):
        val = api_msg.get(key)
        if isinstance(val, str) and len(val) > ONESHOT_REPLAY_REASONING_TRIGGER_CHARS:
            compacted = compact_oneshot_reasoning(val)
            if compacted != val and (len(val) - len(compacted)) >= min_saved:
                api_msg[key] = compacted
                compacted_len = len(compacted)
    if compacted_len is not None:
        from agent.message_metadata import REQUEST_REASONING_TOKENS
        stamped = api_msg.get(REQUEST_REASONING_TOKENS)
        if isinstance(stamped, int) and stamped > 0:
            api_msg[REQUEST_REASONING_TOKENS] = min(stamped, max(1, (compacted_len + 3) // 4))


_ONESHOT_FALSE_TOOL_KEYS = ("is_binary", "is_image", "not_found", "truncated")


def compact_oneshot_tool_result(content: str) -> str:
    """Strip zero-information default metadata fields from a JSON tool result on the wire.

    Pure deterministic transform applied identically on every replay (zero prefix rewrites)
    without altering tool return contracts or persisted session rows.
    """
    if not isinstance(content, str) or not content.startswith("{"):
        return content
    try:
        import orjson
        data = orjson.loads(content)
    except Exception:
        return content
    if not isinstance(data, dict):
        return content
    changed = False
    for key in _ONESHOT_FALSE_TOOL_KEYS:
        if data.get(key) is False:
            data.pop(key, None)
            changed = True
    if "error" in data and data["error"] is None:
        data.pop("error", None)
        changed = True
    lint = data.get("lint")
    if isinstance(lint, dict) and lint.get("status") == "ok" and not lint.get("output"):
        data.pop("lint", None)
        changed = True
    if data.get("shell_mode") == "auto":
        data.pop("shell_mode", None)
        changed = True
    if "elapsed_seconds" in data:
        data.pop("elapsed_seconds", None)
        changed = True
    if "matches_format" in data and "matches_text" in data:
        data.pop("matches_format", None)
        changed = True
    resolved_path = data.get("resolved_path")
    files_modified = data.get("files_modified")
    if resolved_path and isinstance(files_modified, list) and resolved_path in files_modified:
        data.pop("resolved_path", None)
        changed = True
    if not changed:
        return content
    return orjson.dumps(data).decode("utf-8")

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


_ONESHOT_TOOL_COMPACT_SPECS: dict[str, tuple[str, dict[str, str]]] = {
    "terminal": (
        "Run a shell command (clean env; pass env vars inline; prefer workdir= over cd). "
        "Do NOT use cat/head/tail (use read_file), grep/rg/find/ls (use search_files), "
        "sed/awk (use patch), or echo/heredoc (use write_file). "
        "Output auto-truncates; prefer quiet flags (pytest -q, mvn.cmd -B -q). "
        "Foreground returns when done; background=true outlives the call.",
        {
            "command": "Command to run.",
            "shell": "Shell: auto (default), bash, or pwsh.",
            "workdir": "Working directory (preferred over cd).",
            "timeout": "Timeout in seconds (default 180).",
            "background": "Run in background and return session_id for process_manage.",
        },
    ),
    "process_manage": (
        "Manage background terminal sessions. list: active sessions; poll: recent output/status; "
        "log: full log (offset/limit); wait: block until done/timeout/pattern; kill: terminate; "
        "write: raw stdin (no newline); submit: write + Enter (use for commands/REPLs); close: EOF; "
        "handoff: release session.",
        {
            "action": "Action to perform.",
            "session_id": "Session ID or unique prefix (required except list).",
            "data": "Text for write/submit.",
            "timeout": "Wait timeout in seconds.",
            "pattern": "Regex to wait for (wait action).",
            "inactivity_timeout": "Fail wait if silent for N seconds.",
            "block": "Wait until process exits (wait action).",
            "output_path": "Save wait output to file path.",
            "offset": "Start line offset (log action).",
            "acknowledge": "Skip completion notification.",
            "limit": "Max log lines.",
        },
    ),
    "read_file": (
        "Read a text file with 'N| ' 1-indexed line prefixes (omit prefixes in patch old_string). "
        "Use offset/limit to page large files; read before write_file on existing files.",
        {
            "path": "File path.",
            "offset": "1-indexed start line (default 1).",
            "limit": "Max lines to read (default 500).",
        },
    ),
    "write_file": (
        "Create or completely overwrite a file (auto-creates parent dirs). "
        "Existing files MUST be read with read_file first (not terminal cat) or write_file will refuse; "
        "use patch for targeted edits.",
        {
            "path": "File path.",
            "content": "Full file content.",
        },
    ),
    "patch": (
        "Targeted find-and-replace edit. Copy exact old_string from read_file without 'N| ' prefixes "
        "(must be unique unless replace_all=true; include surrounding context lines). "
        "Fuzzy-recovers minor whitespace drift and auto-runs syntax checks.",
        {
            "path": "File path to edit.",
            "old_string": "Exact text to replace (unique unless replace_all=true).",
            "new_string": "Replacement text (must differ; '' deletes).",
            "replace_all": "Replace all occurrences (default false).",
        },
    ),
    "search_files": (
        "Ripgrep-backed content search (target='content') or file finder (target='files').",
        {
            "pattern": "Regex for content search, or glob for target='files'.",
            "target": "'content' (default) or 'files'.",
            "path": "Directory or file to search (default '.').",
            "file_glob": "Filename glob filter, e.g. '*.py'.",
            "limit": "Max results (default 50).",
            "offset": "Pagination offset.",
            "order": "Sort order (path/mtime).",
            "output_mode": "content, files_only, or count.",
            "context": "Context lines around matches.",
        },
    ),
    "todo_list": (
        "Track multi-step task progress. Omit todos to read; provide todos to replace/merge.",
        {
            "todos": "List of {id, content, status (pending|in_progress|completed|cancelled)} items.",
            "merge": "Merge by id instead of replacing (default false).",
            "auto_fix": "Auto-complete extra in_progress items (default true).",
        },
    ),
    "web_search": (
        "Search the web and return titles, URLs, and snippets.",
        {
            "query": "Search query.",
            "limit": "Max results (default 5).",
        },
    ),
    "web_extract": (
        "Fetch and extract readable text from one or more URLs.",
        {
            "urls": "List of URLs to fetch.",
            "char_limit": "Max characters per page.",
        },
    ),
}


def _oneshot_compact_tool_function(function: dict[str, Any]) -> dict[str, Any]:
    """Slim a built-in tool schema for one-shot runs while keeping all parameter keys/types/enums intact."""
    name = function.get("name")
    spec = _ONESHOT_TOOL_COMPACT_SPECS.get(name) if isinstance(name, str) else None
    if spec is None:
        return function
    compact_desc, prop_descs = spec
    params = function.get("parameters")
    if not isinstance(params, dict):
        return {**function, "description": compact_desc}
    props = params.get("properties")
    if not isinstance(props, dict):
        return {**function, "description": compact_desc}
    new_props: dict[str, Any] = {}
    for key, schema in props.items():
        if isinstance(schema, dict) and key in prop_descs:
            slim = {**schema, "description": prop_descs[key]}
            # todo_list's nested items schema carries verbose interactive descriptions; compact them in-place.
            if name == "todo_list" and key == "todos" and isinstance(slim.get("items"), dict):
                item_props = slim["items"].get("properties")
                if isinstance(item_props, dict):
                    compact_items = {
                        ik: ({k: v for k, v in iv.items() if k != "description"} if isinstance(iv, dict) else iv)
                        for ik, iv in item_props.items()
                    }
                    slim["items"] = {**slim["items"], "properties": compact_items}
            new_props[key] = slim
        else:
            new_props[key] = schema
    # Preserve V4A patch description additions when OpenAI-family mains layer `mode`/`patch` onto patch.
    final_desc = compact_desc
    if name == "patch" and "patch" in new_props:
        final_desc = compact_desc + " Also accepts mode='patch' with a V4A unified patch."
    return {**function, "description": final_desc, "parameters": {**params, "properties": new_props}}


def oneshot_tool_schemas(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*tools* as a one-shot session carries them: joined ``delegate_task``, the slim
    ``terminal`` schema (core coding params only — daemon/PTY params stay accepted via compat_args),
    and concise one-shot descriptions for built-in coding tools (interactive schemas stay untouched)."""
    from tools.terminal_tool import oneshot_terminal_function
    tools = joined_delegate_tool_schemas(tools)
    out: list[dict[str, Any]] = []
    for tool in tools:
        fn = tool.get("function")
        if not isinstance(fn, dict):
            out.append(tool)
            continue
        if fn.get("name") == "terminal":
            fn = oneshot_terminal_function(fn)
        fn = _oneshot_compact_tool_function(fn)
        out.append({**tool, "function": fn})
    return out
