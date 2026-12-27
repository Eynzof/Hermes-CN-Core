---
title: "Gemini Cli — Delegate coding to Google Gemini CLI (features, PRs)"
sidebar_label: "Gemini Cli"
description: "Delegate coding to Google Gemini CLI (features, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Gemini Cli

Delegate coding to Google Gemini CLI (features, PRs).

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/autonomous-ai-agents/gemini-cli` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `Gemini`, `Google`, `Code-Review`, `Refactoring`, `PTY`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Gemini CLI Skill

Delegate coding, refactoring, debugging, and code-review tasks to Google
[Gemini CLI](https://github.com/google-gemini/gemini-cli) (`gemini`) via
`terminal` and `process`. Gemini CLI supports both non-interactive headless
runs (`-p` / `--prompt`) with JSON/NDJSON streaming and multi-turn interactive
PTY sessions. It runs outside git repositories as well, though git repos are
recommended for safe diff review.

## When to Use

- Delegating one-shot feature implementation, bug fixes, test authoring, or refactoring to `gemini -p`.
- Running structured code reviews or diff analyses with `-o json` or `-o stream-json`.
- Leveraging Gemini's large context window across multiple directories via `--include-directories`.
- Driving multi-turn interactive coding sessions through `tmux` / PTY when iterative back-and-forth is needed.

## Prerequisites

- **Install:** `npm install -g @google/gemini-cli` (requires Node.js 20+)
- **Verify binary:** run `gemini --version` and `gemini --help` via `terminal`.
- **Auth (choose one):**
  - **API key (recommended for headless/CI):** export `GEMINI_API_KEY` (Google AI Studio) or `GOOGLE_API_KEY` (with `GOOGLE_GENAI_USE_VERTEXAI=true` and `GOOGLE_CLOUD_PROJECT` for Vertex AI).
  - **Google account OAuth:** run `gemini` interactively once to complete sign-in; session state is stored in `~/.gemini/`.
- **Project context:** Gemini CLI automatically loads `~/.gemini/GEMINI.md`, `./GEMINI.md`, and `.gemini/settings.json` when present.

## How to Run

### Mode 1: Non-Interactive Headless (`-p` / `--prompt`) — Preferred

Runs a single prompt, executes allowed tools, prints output, and exits with no interactive dialogs.

```
terminal(command="gemini -p 'Explain the request lifecycle in src/server.ts' --approval-mode plan -o json", workdir="/path/to/project", timeout=120)
```

For piped context (e.g., PR diffs or logs), stdin is combined with the `-p` prompt:

```
terminal(command="git diff origin/main...HEAD | gemini -p 'Review this diff for bugs, security issues, and missing tests.' --approval-mode plan", workdir="/path/to/project", timeout=120)
```

### Background Run with Streaming JSON (Tasks > 30s)

Use `-o stream-json` with `background=true, notify_on_complete=true` so Hermes can monitor live progress without blocking:

```
terminal(command="gemini -p 'Add retry logic to the HTTP client and update unit tests' --model pro --approval-mode auto_edit -o stream-json", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Multi-Directory Scope & Session Resume

```
# Expand readable/editable workspace beyond workdir
terminal(command="gemini -p 'Align API types between backend and shared package' --include-directories ../shared --approval-mode auto_edit -o stream-json", workdir="/path/to/backend", timeout=180)

# List and resume a previous session in the same project directory
terminal(command="gemini --list-sessions", workdir="/path/to/project", timeout=30)
terminal(command="gemini --resume latest -p 'Now add unit tests for the new validation rules' --approval-mode auto_edit -o json", workdir="/path/to/project", timeout=180)
```

### Mode 2: Interactive PTY via `tmux` — Multi-Turn Sessions

Use interactive mode only when multi-turn exploration or interactive slash commands (`/model`, `/compress`, `/memory`, `/stats`, `/quit`) are required:

```
terminal(command="tmux new-session -d -s gemini-work -x 140 -y 40")
terminal(command="tmux send-keys -t gemini-work 'cd /path/to/project && gemini --model pro' Enter")
terminal(command="sleep 5 && tmux capture-pane -t gemini-work -p -S -40")
terminal(command="tmux send-keys -t gemini-work 'Audit src/auth for race conditions before making changes' Enter")
terminal(command="sleep 20 && tmux capture-pane -t gemini-work -p -S -60")
terminal(command="tmux send-keys -t gemini-work '/quit' Enter && sleep 1 && tmux kill-session -t gemini-work")
```

Always read the pane with `tmux capture-pane` before sending `Enter` to confirm any tool approval prompt; never send blind timed `Enter` keystrokes.

## Quick Reference

### Common CLI Flags

| Flag | Effect |
|------|--------|
| `-p, --prompt <text>` | Non-interactive headless mode; runs one task and exits |
| `-m, --model <model>` | Select model alias (`auto`, `pro`, `flash`, `flash-lite`) or explicit model ID (e.g., `gemini-2.5-pro`, `gemini-2.5-flash`) |
| `--approval-mode <mode>` | Tool approval policy: `default`, `plan` (read-only), `auto_edit` (auto-approve edits), or `yolo` (auto-approve all) |
| `-y, --yolo` | Shorthand for `--approval-mode yolo` (auto-approve all tool calls without confirmation) |
| `-o, --output-format <fmt>` | Output format: `text` (default), `json` (single structured result), `stream-json` (newline-delimited JSON events) |
| `--include-directories <paths>` | Include extra directories beyond `workdir` (comma-separated or repeatable) |
| `-s, --sandbox` | Run tool executions inside Gemini CLI's sandbox (macOS Seatbelt, Docker, or Podman) |
| `-r, --resume [latest\|idx\|uuid]` | Resume a saved session for the current directory |
| `--list-sessions` | List saved sessions in the current directory |
| `-d, --debug` | Enable verbose debug diagnostics |
| `--version` / `--help` | Print version or CLI usage |

### Read-Only vs Write Authorization Boundaries

| Mode | Capabilities | When to Use |
|------|--------------|-------------|
| `--approval-mode plan` | Read-only inspection and planning; blocks mutating writes and shell execution | Code reviews, architecture analysis, safe exploration |
| `--approval-mode auto_edit` | Auto-approves file edits within workspace; non-edit shell/destructive actions still require approval | Scoped code edits where shell commands should stay gated |
| `--approval-mode yolo` / `-y` | Auto-approves every tool call (file edits, shell commands, network) | Opt-in only when full autonomy is explicitly requested; prefer pairing with `--sandbox` (`-s`) or running inside a container/VM |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or asking Gemini CLI to commit/push/open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Settings & Context Files

| Path | Scope |
|------|-------|
| `~/.gemini/settings.json` | Global user settings (default model, sandbox backend, MCP servers, policy rules) |
| `.gemini/settings.json` | Project-level settings |
| `~/.gemini/GEMINI.md` | Global user instructions |
| `./GEMINI.md` | Project instructions loaded automatically at startup |

### Standardized Exit Codes

| Code | Meaning | Typical Remedy |
|------|---------|----------------|
| `0` | Success | Proceed to diff and test verification |
| `41` | `FatalAuthenticationError` | Set `GEMINI_API_KEY` / `GOOGLE_API_KEY` or run interactive `gemini` to sign in |
| `42` | `FatalInputError` | Check `-p` prompt text and CLI flag syntax |
| `44` | `FatalSandboxError` | Verify Docker/Podman/Seatbelt availability or rerun without `-s` only if authorized |
| `52` | `FatalConfigError` | Inspect `~/.gemini/settings.json` and `.gemini/settings.json` with `read_file` |
| `53` | `FatalTurnLimitedError` | Narrow the task scope or continue with `--resume latest` |

## Procedure

1. **Verify CLI readiness.** Run `gemini --version` via `terminal`. Ensure either `GEMINI_API_KEY` / `GOOGLE_API_KEY` or an existing `~/.gemini/` OAuth session is configured without printing secret values.
2. **Select the least-privileged approval mode.** Use `--approval-mode plan` for read-only reviews and audits; use `--approval-mode auto_edit` for scoped code edits; use `-y` / `--approval-mode yolo` only with explicit user authorization and appropriate isolation (`--sandbox`, container, or VM).
3. **Run headless `-p` with structured output.** Use `-o stream-json` (plus `background=true, notify_on_complete=true` for tasks expected to exceed 30s) or `-o json` for short one-shots. Always pass explicit `workdir`.
4. **Inspect results and exit code.** Check the exit code (`0` vs `41`/`42`/`44`/`52`/`53`), inspect modified files via `read_file` / `search_files`, and review `git diff` plus project tests via `terminal`.
5. **Continue or clean up.** For follow-up fixes in the same directory, resume with `--resume latest` (or a specific session UUID). If `tmux` was used for interactive work, kill the session (`tmux kill-session -t <name>`) when finished.
6. **Report back.** Summarize files changed, commands verified, exit status, and any remaining risks.

## Pitfalls

1. **Unattended `default` mode blocks or denies writes.** In headless `-p` mode without an interactive user, tool calls needing approval cannot be confirmed interactively. Explicitly pick `plan` (read-only), `auto_edit` (edits only), or `yolo` (explicitly authorized full execution).
2. **`--yolo` grants unrestricted host shell access unless sandboxed.** Never treat a git worktree as a security boundary; pair `-y` with `--sandbox` (`-s`) or an isolated container/VM when running untrusted code or broad shell commands.
3. **Do not confuse Hermes OAuth with Gemini CLI auth.** Hermes's own Google provider credentials do not automatically authenticate the standalone `gemini` CLI; verify `GEMINI_API_KEY` or `~/.gemini/` sign-in independently.
4. **Check exit code `41` vs `53` before retrying.** Retrying blindly on `41` (auth error) or `52` (malformed `settings.json`) will keep failing; fix auth/config first. On `53` (turn limit), split the task or resume selectively.
5. **Sandbox backend failures (`44`) in headless services.** Nested container/Seatbelt sandboxes can fail under service managers or Docker-in-Docker environments; diagnose with `-d` before relaxing isolation.
6. **Interactive mode requires PTY / `tmux`.** Launching bare `gemini` without `-p` or a PTY hangs waiting for terminal input; always use `-p` for automation or `tmux` with `capture-pane` for interactive sessions.
7. **Clean up background `tmux` sessions.** Orphaned `tmux` sessions consume memory and lock project files; always terminate them after collecting output.

## Verification

Confirm CLI availability via `terminal`:

```
terminal(command="gemini --version && gemini --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="gemini -p 'Respond with exactly: GEMINI_SMOKE_OK' --approval-mode plan -o json", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON output parses cleanly and its response text contains `GEMINI_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
