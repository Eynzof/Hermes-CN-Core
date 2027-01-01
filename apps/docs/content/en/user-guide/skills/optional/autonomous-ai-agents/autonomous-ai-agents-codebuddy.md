---
title: "Codebuddy — Delegate coding to CodeBuddy Code CLI (features, PRs)"
sidebar_label: "Codebuddy"
description: "Delegate coding to CodeBuddy Code CLI (features, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Codebuddy

Delegate coding to CodeBuddy Code CLI (features, PRs).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/codebuddy` |
| Path | `optional-skills/autonomous-ai-agents/codebuddy` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `CodeBuddy`, `Tencent`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# CodeBuddy Code CLI Skill

Delegate coding, refactoring, debugging, and code-review tasks to Tencent
Cloud's [CodeBuddy Code CLI](https://copilot.tencent.com) (`codebuddy`, npm
package `@tencent-ai/codebuddy-code`) via `terminal` and `process`. CodeBuddy
supports non-interactive headless prompts (`-p`), `text` / `json` /
`stream-json` outputs, unattended execution (`-y` /
`--dangerously-skip-permissions`), and interactive PTY sessions.

## When to Use

- Delegating one-shot feature work, bug fixes, or refactoring to `codebuddy -p`.
- Running structured code reviews or diagnostics with `--output-format json` or `--output-format stream-json`.
- Supervising longer unattended tasks via `background=true` and `process`.
- Working with Tencent Cloud / WeChat OAuth or enterprise CodeBuddy accounts in a local repository.

## Prerequisites

- **Install:**
  - npm: `npm install -g @tencent-ai/codebuddy-code`
  - macOS / Linux: download `https://copilot.tencent.com/cli/install.sh` with `curl -fsSL`, inspect it, and run `bash install.sh`
  - Windows (PowerShell): download and inspect `https://copilot.tencent.com/cli/install.ps1` and run it in PowerShell
- **Verify binary:** run `codebuddy --version` and `codebuddy --help` via `terminal` (common path: `~/.local/bin/codebuddy`).
- **Auth:** run `codebuddy` interactively once to sign in via Mainland China (WeChat / Tencent Cloud) or international OAuth; credentials are stored under `~/.codebuddy/`.
- **Privacy rule:** verify auth by checking `~/.codebuddy/` presence only; never print raw tokens or credential files.

## How to Run

### Mode 1: Read-Only Inspection (Without `-y`)

For code reviews, architecture questions, and read-only audits, omit `-y` and
state the read-only boundary explicitly:

```
terminal(command="codebuddy -p 'Inspect src/gateway for timeout handling issues without modifying files' --output-format json", workdir="/path/to/project", timeout=120)
```

### Mode 2: One-Shot Write Task (`-p` + `-y`)

When workspace edits and command execution are explicitly authorized:

```
terminal(command="codebuddy -p 'Fix the retry jitter calculation in src/http.ts and update tests' --output-format stream-json -y", workdir="/path/to/project", timeout=180)
```

### Mode 3: Background Run with Streaming JSON (Tasks > 30s)

Use `--output-format stream-json` with `background=true, notify_on_complete=true`
so Hermes can track live progress without blocking:

```
terminal(command="codebuddy -p 'Add integration tests for webhook verification and run the suite' --output-format stream-json -y", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 4: Interactive Session via PTY / `tmux`

Use interactive mode only when multi-turn terminal back-and-forth is needed:

```
terminal(command="codebuddy", workdir="/path/to/project", background=true, pty=true)
# Submit input via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common CLI Flags

| Flag | Purpose |
|------|---------|
| `-p <prompt>` | Non-interactive headless prompt; runs task and exits |
| `--output-format <text\|json\|stream-json>` | Select plain text, single JSON object, or NDJSON event stream |
| `-y, --dangerously-skip-permissions` | Auto-approve tool calls without interactive confirmation |
| `--version` / `--help` | Print installed version or CLI usage |

### Permission Boundaries

| Configuration | Capabilities | When to Use |
|---------------|--------------|-------------|
| `-p` without `-y` + read-only prompt | Avoids unattended permission bypass for mutating actions | Code reviews, architecture audits, smoke tests |
| `-y` / `--dangerously-skip-permissions` | Auto-approves file edits and shell execution in `workdir` | Opt-in only when full workspace automation is explicitly authorized |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing CodeBuddy to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.codebuddy/` | CodeBuddy CLI settings, MCP config, and OAuth credential state (never print secrets) |

## Procedure

1. **Verify CLI and auth readiness.** Run `codebuddy --version` via `terminal` and confirm `~/.codebuddy/` sign-in state exists without printing secret files.
2. **Choose permission scope.** Omit `-y` for read-only audits; enable `-y` only when workspace edits and shell commands are explicitly authorized.
3. **Run `codebuddy -p` with structured output.** Use `--output-format json` for short one-shots (&lt; 30s) or `--output-format stream-json` with `background=true, notify_on_complete=true` for longer runs, monitoring via `process(action="poll"|"log")`.
4. **Verify results on disk.** Check exit code `0`, inspect modified files with `read_file` or `search_files`, and review `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, commands verified, exit status, and any remaining risks.

## Pitfalls

1. **Interactive OAuth sign-in is required on first use.** If headless runs fail with authentication errors, ask the user to run `codebuddy` interactively once to complete Mainland China or international login.
2. **`-y` skips all tool confirmations.** Pair `-y` with explicit workspace scoping and inspect `git diff` afterward; never treat a git worktree as a security sandbox.
3. **Unattended write tasks stall without `-y`.** In headless `-p` mode, prompts needing human approval cannot be confirmed without a TTY.
4. **Bare `codebuddy` without `-p` or PTY hangs.** Always pass `-p` for automation or `pty=true` for interactive sessions.
5. **Avoid concurrent write runs in one directory.** Isolate parallel tasks in separate workdirs or user-approved git worktrees.

## Verification

Confirm CLI installation via `terminal`:

```
terminal(command="codebuddy --version && codebuddy --help", timeout=30)
```

Run a read-only live smoke test when signed in:

```
terminal(command="codebuddy -p 'Respond with exactly: CODEBUDDY_SMOKE_OK' --output-format json", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON output parses cleanly and includes `CODEBUDDY_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
