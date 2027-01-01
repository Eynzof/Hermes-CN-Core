---
title: "Pi — Delegate coding to Pi Coding Agent CLI (JSON/RPC, edits)"
sidebar_label: "Pi"
description: "Delegate coding to Pi Coding Agent CLI (JSON/RPC, edits)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Pi

Delegate coding to Pi Coding Agent CLI (JSON/RPC, edits).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/pi` |
| Path | `optional-skills/autonomous-ai-agents/pi` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `Pi`, `Multi-Model`, `RPC`, `JSON`, `Refactoring`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Pi Coding Agent Skill

Delegate coding, refactoring, debugging, and code-review tasks to
[Pi Coding Agent](https://pi.dev) (`pi`, upstream
`https://github.com/earendil-works/pi`, formerly `badlogic/pi-mono`) via
`terminal` and `process`. Pi supports single-shot print prompts (`-p`),
structured JSON event streaming (`--mode json`), long-lived stdin/stdout RPC
(`--mode rpc`), and interactive terminal sessions across multiple model
providers.

> **Auto-execution warning:** Pi executes `read`, `write`, `edit`, and `bash`
> tools automatically by default without a confirmation gate or `--yolo` flag.
> For any read-only review, audit, or inspection task, you **must** pass
> `--tools read,grep,find,ls` to block file edits and shell commands.

## When to Use

- Delegating one-shot feature work, bug fixes, or refactoring to `pi -p` or `pi --mode json`.
- Driving structured, event-streamed multi-model coding runs without an interactive TUI.
- Integrating Pi over stdin/stdout JSON-RPC with `pi --mode rpc --no-session`.
- Running read-only codebase audits with `--tools read,grep,find,ls` enforced at the CLI layer.

## Prerequisites

- **Install:** `npm install -g @earendil-works/pi-coding-agent` (formerly `@mariozechner/pi-coding-agent`; requires Node.js 22.19+), or download and inspect the official installer script from `https://pi.dev/install.sh` (`curl -fsSL https://pi.dev/install.sh -o pi-install.sh`, then run `sh pi-install.sh`).
- **Verify binary:** run `pi --version` and `pi --help` via `terminal` (common install path: `~/.local/bin/pi`).
- **Auth (choose one):**
  - **Saved CLI credentials:** sign in interactively once; Pi stores auth metadata in `~/.pi/agent/auth.json` under `~/.pi/agent/`.
  - **Provider environment variables:** export the target provider's key such as `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, or `DEEPSEEK_API_KEY`.
- **Privacy rule:** verify credentials by checking file presence or non-empty env vars only; never print raw API keys or secrets from `~/.pi/agent/auth.json`.

## How to Run

### Mode 1: Read-Only Inspection (`--tools read,grep,find,ls`)

Always restrict Pi's active tool list when you only want analysis, architecture
review, or diff inspection:

```
terminal(command="pi -p 'Review src/auth for race conditions and report concrete findings' --tools read,grep,find,ls", workdir="/path/to/project", timeout=120)
```

For structured event parsing during a read-only run, switch to `--mode json`:

```
terminal(command="pi --mode json --tools read,grep,find,ls 'Summarize the request lifecycle and list test gaps'", workdir="/path/to/project", timeout=120)
```

### Mode 2: One-Shot Write Task & Streaming JSON (Preferred for Code Changes)

For short tasks (&lt; 30s) in an explicitly authorized workspace:

```
terminal(command="pi -p 'Add unit tests for the retry backoff helper and run the test suite'", workdir="/path/to/project", timeout=180)
```

For tasks expected to take more than 30s, run `--mode json` in the background
so Hermes can inspect progress without blocking:

```
terminal(command="pi --mode json 'Refactor the parser error handling and run the relevant tests'", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 3: Ephemeral JSON-RPC Mode (`--mode rpc --no-session`)

Use RPC mode when an outer controller or harness exchanges structured requests
over stdin/stdout without persisting session history:

```
terminal(command="pi --mode rpc --no-session", workdir="/path/to/project", background=true)
# Send JSON-RPC requests with process(action="write", ...) and inspect with process(action="log", ...)
```

### Mode 4: Interactive Session via PTY / `tmux`

Use an interactive session only when multi-turn exploration is needed:

```
terminal(command="pi", workdir="/path/to/project", background=true, pty=true)
# Submit input via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly when done via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common CLI Flags

| Flag | Purpose |
|------|---------|
| `-p <prompt>` | Non-interactive print mode; executes the prompt and exits |
| `--mode json` | Emit structured JSON event stream on stdout for programmatic monitoring |
| `--mode rpc` | Run Pi as a stdin/stdout JSON-RPC worker |
| `--no-session` | Disable session history persistence (recommended for ephemeral RPC or scratch runs) |
| `--tools <list>` | Explicit comma-separated allowlist of tools; pass `--tools read,grep,find,ls` for read-only tasks |
| `--version` / `--help` | Print installed version or full CLI flag reference |

### Tool Authorization Boundaries

| Configuration | Capabilities | When to Use |
|---------------|--------------|-------------|
| `--tools read,grep,find,ls` | Read-only file inspection and search; disables file writes and shell execution | Code reviews, security audits, architecture analysis, smoke tests |
| Default toolset (`read/write/edit/bash`) | Automatically edits files and executes shell commands in `workdir` with no prompt gate | Explicitly authorized feature implementation, bug fixes, test runs |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing Pi to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.pi/agent/` | Pi agent configuration and state directory |
| `~/.pi/agent/auth.json` | Saved provider credentials (never print contents) |

## Procedure

1. **Verify CLI and auth readiness.** Run `pi --version` via `terminal`. Confirm `~/.pi/agent/auth.json` exists or the required provider API key env var is set without printing secret values.
2. **Choose tool boundary before launching.** For reviews, audits, or exploration, always include `--tools read,grep,find,ls`. Only allow the default read/write/edit/bash toolset when the user authorized edits and shell execution in `workdir`.
3. **Run non-interactively with explicit `workdir` and timeout.** Use `pi -p` or `pi --mode json` in foreground for short tasks (&lt; 30s), or `background=true, notify_on_complete=true` for longer work. Monitor background runs via `process(action="poll"|"log")`.
4. **Inspect output and repository state.** Verify exit code `0`, inspect modified files with `read_file` or `search_files`, and check `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, commands verified, exit status, and any remaining risks.

## Pitfalls

1. **No `--yolo` flag — writes and shell execution are on by default.** Unlike CLIs that default to interactive approval prompts, Pi executes `read/write/edit/bash` automatically. Forgetting `--tools read,grep,find,ls` on a review prompt can lead to unintended file edits or shell calls.
2. **Node.js version floor.** The `@earendil-works/pi-coding-agent` npm package requires Node.js 22.19+; older Node runtimes fail at startup.
3. **Package rename.** Upstream moved from `@mariozechner/pi-coding-agent` (`badlogic/pi-mono`) to `@earendil-works/pi-coding-agent` (`earendil-works/pi`); check `pi --version` if an older global binary shadows the newer install.
4. **Bare `pi` without PTY hangs.** Always pass `-p` or `--mode json` for unattended calls, or `pty=true` for interactive sessions.
5. **Do not share one working directory across parallel runs.** Isolate concurrent Pi delegations in separate workdirs or user-approved git worktrees to avoid conflicting edits.

## Verification

Confirm binary availability via `terminal`:

```
terminal(command="pi --version && pi --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="pi -p 'Respond with exactly: PI_SMOKE_OK' --tools read,grep,find,ls", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- Stdout includes `PI_SMOKE_OK`.
- Working tree remains untouched (`git status --short` is unchanged).
