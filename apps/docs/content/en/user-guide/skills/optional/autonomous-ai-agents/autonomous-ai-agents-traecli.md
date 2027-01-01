---
title: "Traecli — Delegate coding to ByteDance TRAE CLI (features, PRs)"
sidebar_label: "Traecli"
description: "Delegate coding to ByteDance TRAE CLI (features, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Traecli

Delegate coding to ByteDance TRAE CLI (features, PRs).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/traecli` |
| Path | `optional-skills/autonomous-ai-agents/traecli` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `TRAE`, `ByteDance`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# TRAE CLI (`traecli`) Skill

Delegate coding, refactoring, debugging, and diff-review tasks to ByteDance's
official commercial [TRAE CLI](https://www.trae.cn) (`traecli`, international
site `https://www.trae.ai`) via `terminal` and `process`. TRAE CLI mirrors
Codex CLI's `exec` architecture with structured `--json` event output, sandbox
modes (`--sandbox workspace-write`), and built-in uncommitted review
(`traecli review --uncommitted`).

> **Critical flag and binary warnings:**
> 1. **`-p` is `--profile`, NEVER prompt!** Passing `traecli -p "<task>"` selects
>    a configuration profile instead of running a prompt. Non-interactive
>    delegation **must** use `traecli exec ... "<task>"`.
> 2. **Binary name is `traecli`:** do not confuse it with `trae` (the TRAE IDE
>    desktop launcher) or `trae-cli` (the open-source research framework
>    `bytedance/trae-agent`).

## When to Use

- Delegating one-shot feature work, bug fixes, or refactoring to `traecli exec`.
- Running structured JSON-streamed coding runs inside `--sandbox workspace-write`.
- Reviewing local working-tree changes with `traecli review --uncommitted`.
- Supervising longer coding tasks asynchronously via `background=true` and `process`.

## Prerequisites

- **Install:**
  - macOS / Linux: download `https://trae.cn/trae-cli/install.sh` with `curl -fsSL`, inspect it, and run `sh install.sh`
  - Windows (PowerShell): download and inspect `https://trae.cn/trae-cli/install.ps1` and run it in PowerShell
- **Verify binary:** run `traecli --version` (or `traecli -V`) and `traecli exec --help` via `terminal` (common path: `~/.local/bin/traecli`).
- **Auth:** credentials and CLI state live under `~/.trae/cli/` (overridable via `TRAECLI_HOME`, sharing parent `~/.trae`). Check login status via `traecli login status` or inspect `~/.trae/cli/` existence without printing raw tokens.

## How to Run

### Mode 1: Non-Interactive Headless `exec` (Preferred)

Always use the `exec` subcommand — never `-p` — to pass a prompt
non-interactively:

```
terminal(command="traecli exec --json --sandbox workspace-write 'Add unit tests for the retry parser and run pytest'", workdir="/path/to/project", timeout=180)
```

For read-only audits or ephemeral inspection outside a git repo, add
`--ephemeral` (and `--skip-git-repo-check` when `workdir` is not a git
repository):

```
terminal(command="traecli exec --json --sandbox read-only --ephemeral 'Audit src/auth for token validation gaps'", workdir="/path/to/project", timeout=120)
```

Write the final output to a file with `-o <path>` when another step will read
it via `read_file`:

```
terminal(command="traecli exec --json --sandbox read-only --ephemeral -o review-summary.md 'Summarize security risks in src/server.ts'", workdir="/path/to/project", timeout=120)
```

### Mode 2: Background Run with JSON Stream (Tasks > 30s)

```
terminal(command="traecli exec --json --sandbox workspace-write 'Refactor database retry logic and verify tests pass'", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 3: Uncommitted Diff Review (`traecli review`)

```
terminal(command="traecli review --uncommitted", workdir="/path/to/project", timeout=120)
```

### Mode 4: Interactive Session via PTY / `tmux`

Use interactive mode only when multi-turn exploration is needed:

```
terminal(command="traecli", workdir="/path/to/project", background=true, pty=true)
# Submit input via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common Subcommands & Flags

| Command / Flag | Purpose |
|----------------|---------|
| `traecli exec "<task>"` | Non-interactive headless execution (required for automation) |
| `--json` | Emit structured JSON event stream on stdout |
| `--sandbox <mode>` | Execution sandbox preset (e.g., `read-only`, `workspace-write`) |
| `-o <file>` | Write final assistant message to a file |
| `--ephemeral` | Run without persisting session history |
| `--skip-git-repo-check` | Allow running `exec` outside a git repository |
| `traecli review --uncommitted` | Review uncommitted changes in the current git workspace |
| `-p, --profile <name>` | Select a named configuration profile (**NOT** a prompt flag) |
| `traecli login status` | Check authentication state |
| `-V, --version` / `--help` | Print installed version or CLI usage |

### Sandbox Boundaries

| Sandbox Mode | Capabilities | When to Use |
|--------------|--------------|-------------|
| `--sandbox read-only` | Inspection and analysis without mutating workspace files | Code reviews, security audits, smoke tests |
| `--sandbox workspace-write` | Edits and commands scoped to the target workspace | Default for authorized coding, bug fixes, and test runs |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing TRAE CLI to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.trae/cli/` | TRAE CLI config and credential metadata (`TRAECLI_HOME` overrides) |
| `~/.trae/` | Shared TRAE root directory |

## Procedure

1. **Verify binary and auth.** Run `traecli --version` and `traecli login status` via `terminal` without echoing raw tokens.
2. **Select the right subcommand and sandbox.** Use `traecli review --uncommitted` for local diff reviews, `traecli exec --sandbox read-only --ephemeral` for read-only analysis, or `traecli exec --json --sandbox workspace-write` for authorized edits. Never pass a task prompt to `-p`.
3. **Run with explicit `workdir` and timeout.** Use foreground `terminal` for short runs (&lt; 30s) or `background=true, notify_on_complete=true` for longer work, monitoring via `process(action="poll"|"log")`.
4. **Verify results on disk.** Check exit code `0`, inspect changed files with `read_file` or `search_files`, and check `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, commands verified, exit status, and remaining risks.

## Pitfalls

1. **`-p` means `--profile`, NEVER prompt.** Treating `traecli` like `-p`-based CLIs will fail with a profile error or load the wrong config. Always use `traecli exec "<task>"`.
2. **Binary confusion (`traecli` vs `trae` vs `trae-cli`).** `trae` opens the desktop IDE and `trae-cli` belongs to the open-source research repo `bytedance/trae-agent`; always invoke `traecli`.
3. **Running outside a git repo.** Without a `.git` directory, `traecli exec` refuses unless `--skip-git-repo-check` is passed.
4. **Bare `traecli` without `exec` or PTY hangs.** Always use `traecli exec` for non-interactive runs or `pty=true` for interactive sessions.
5. **Isolate parallel write sessions.** Do not run multiple `workspace-write` jobs concurrently in the same directory.

## Verification

Confirm binary installation via `terminal`:

```
terminal(command="traecli --version && traecli exec --help", timeout=30)
```

Run a read-only live smoke test when signed in:

```
terminal(command="traecli exec --json --sandbox read-only --ephemeral --skip-git-repo-check 'Respond with exactly: TRAECLI_SMOKE_OK'", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON stream contains `TRAECLI_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
