---
title: "Cursor Agent — Delegate coding to Cursor CLI (features, edits, PRs)"
sidebar_label: "Cursor Agent"
description: "Delegate coding to Cursor CLI (features, edits, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Cursor Agent

Delegate coding to Cursor CLI (features, edits, PRs).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/cursor-agent` |
| Path | `optional-skills/autonomous-ai-agents/cursor-agent` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `Cursor`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Cursor CLI (`cursor-agent`) Skill

Delegate coding, refactoring, debugging, and code-review tasks to
[Cursor CLI](https://cursor.com/cli) (`cursor-agent`) via `terminal` and
`process`. Cursor CLI supports non-interactive print execution (`-p`),
structured JSON output (`--output-format json`), unattended edit/command
approval (`--force`), and interactive PTY sessions.

> **Binary collision warning:** Always invoke the unambiguous `cursor-agent`
> binary. Newer Cursor CLI installations also expose a short `agent` alias,
> which can collide with unrelated tools on `PATH`. Never call bare `agent`
> without first confirming `agent --version` identifies Cursor CLI.

## When to Use

- Delegating one-shot feature work, bug fixes, or refactoring to `cursor-agent -p`.
- Running structured code reviews or codebase analyses with `--output-format json`.
- Supervising longer coding tasks asynchronously via `background=true` and `process`.
- Leveraging an existing Cursor subscription or `CURSOR_API_KEY` from the terminal.

## Prerequisites

- **Install:** download `https://cursor.com/install` with `curl -fsS`, inspect it, and run `bash install` (see `https://cursor.com/cli` for Windows and platform-specific installer instructions).
- **Verify binary:** run `cursor-agent --version` and `cursor-agent --help` via `terminal`.
- **Auth (choose one):**
  - **API key (recommended for headless/CI):** export `CURSOR_API_KEY`.
  - **Local Cursor CLI login:** sign in interactively once and verify session state with `cursor-agent status` (or `agent status` only after confirming the binary belongs to Cursor).
- **Privacy rule:** never print raw `CURSOR_API_KEY` values or credential files.

## How to Run

### Mode 1: Read-Only Inspection (Without `--force`)

For code reviews, architecture analysis, and diagnostics, omit `--force` so
Cursor CLI does not auto-apply mutating edits or shell commands unattended:

```
terminal(command="cursor-agent -p 'Review src/billing for idempotency gaps without modifying files' --output-format json", workdir="/path/to/project", timeout=120)
```

### Mode 2: One-Shot Write Task (`-p` + `--force`)

When edits and command execution in `workdir` are explicitly authorized:

```
terminal(command="cursor-agent -p 'Add edge-case tests for src/parser.ts and fix failing assertions' --output-format json --force", workdir="/path/to/project", timeout=180)
```

### Mode 3: Background Run (Tasks > 30s)

For longer multi-file edits or test suites, run in the background and monitor
with `process`:

```
terminal(command="cursor-agent -p 'Refactor the retry client and verify unit tests pass' --output-format json --force", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 4: Interactive Session via PTY / `tmux`

Use interactive mode only when multi-turn terminal exploration is needed:

```
terminal(command="cursor-agent", workdir="/path/to/project", background=true, pty=true)
# Send follow-ups via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common CLI Flags

| Flag / Subcommand | Purpose |
|-------------------|---------|
| `-p <prompt>` | Non-interactive print/headless execution; runs task and exits |
| `--output-format json` | Emit structured JSON output on stdout |
| `--force` | Auto-approve file edits and shell commands without interactive confirmation |
| `cursor-agent status` | Check local Cursor CLI authentication status |
| `--version` / `--help` | Print installed version or CLI usage |

### Authorization Boundaries

| Configuration | Capabilities | When to Use |
|---------------|--------------|-------------|
| `-p` without `--force` + read-only prompt | Avoids unattended write/command auto-approval | Code reviews, architecture audits, smoke tests |
| `-p --force` | Auto-approves workspace edits and shell commands without prompts | Opt-in only when full workspace automation is explicitly authorized |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing Cursor CLI to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Auth Environment & Status

| Item | Purpose |
|------|---------|
| `CURSOR_API_KEY` | Headless API key for non-interactive or CI runs (never print value) |
| `cursor-agent status` | Local login state check for interactive Cursor CLI accounts |

## Procedure

1. **Verify binary identity and auth.** Run `cursor-agent --version` via `terminal`. Confirm `CURSOR_API_KEY` is exported or `cursor-agent status` reports an active login without printing secrets.
2. **Choose execution scope.** Omit `--force` for read-only reviews and diagnostics; pass `--force` only when edits and commands in `workdir` are explicitly authorized.
3. **Launch `cursor-agent -p`.** Use foreground `terminal` for short runs (&lt; 30s) or `background=true, notify_on_complete=true` for longer work, monitoring via `process(action="poll"|"log")`.
4. **Verify results on disk.** Check exit code `0`, parse JSON output, inspect modified files via `read_file` or `search_files`, and check `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, commands verified, exit status, and any remaining risks.

## Pitfalls

1. **Never assume bare `agent` is Cursor CLI.** Many developer environments have unrelated `agent` binaries on `PATH`. Always invoke `cursor-agent`, or verify `agent --version` explicitly mentions Cursor before using the alias.
2. **`--force` bypasses interactive confirmations.** Never pair `--force` with untrusted prompts or broad directories; review `git diff` after every run.
3. **Headless write runs fail or block without `--force`.** When authorized code edits stall or decline in `-p` mode, pass `--force` explicitly.
4. **Bare `cursor-agent` without `-p` or PTY hangs.** Always pass `-p` for non-interactive automation or `pty=true` for interactive sessions.
5. **Isolate parallel write runs.** Do not run multiple `--force` sessions concurrently inside the same working directory.

## Verification

Confirm binary installation via `terminal`:

```
terminal(command="cursor-agent --version && cursor-agent --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="cursor-agent -p 'Respond with exactly: CURSOR_SMOKE_OK' --output-format json", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON output parses cleanly and contains `CURSOR_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
