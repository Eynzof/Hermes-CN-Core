---
title: "Mcode — Delegate coding to MiniMax Code CLI (features, PRs)"
sidebar_label: "Mcode"
description: "Delegate coding to MiniMax Code CLI (features, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Mcode

Delegate coding to MiniMax Code CLI (features, PRs).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/mcode` |
| Path | `optional-skills/autonomous-ai-agents/mcode` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `MiniMax`, `MCode`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# MiniMax Code CLI (`mcode`) Skill

Delegate coding, refactoring, debugging, and code-review tasks to
[MiniMax Code CLI](https://github.com/MiniMax-AI/minimax-code) (`mcode`) via
`terminal` and `process`. MiniMax Code CLI provides a dedicated headless `exec`
subcommand with explicit workspace selection (`--cwd`), structured output
formats (`text`, `json`, `stream-json`), `--prompt-mode coding`, and reasoning
effort control (`--effort`).

> **Binary distinction:** MiniMax's coding agent binary is **`mcode`** — NOT
> `mmx`. `mmx` is MiniMax's separate multimodal media and search API tool and
> does not execute coding-agent sessions.

## When to Use

- Delegating one-shot feature work, bug fixes, or refactoring to `mcode exec`.
- Running structured streaming runs with `--output-format stream-json --prompt-mode coding`.
- Supervising longer coding tasks asynchronously via `background=true` and `process`.
- Leveraging MiniMax M Plan credentials for fast coding and review iterations.

## Prerequisites

- **Install:**
  - macOS / Linux: download `https://filecdn.minimax.chat/public/install.sh` with `curl -fsSL`, inspect it, and run `bash install.sh`
  - Windows (PowerShell): download and inspect `https://filecdn.minimax.chat/public/install.ps1` and run it in PowerShell
  - npm: `npm install -g @minimax-ai/code` (requires Node.js 22.19+)
- **Verify binary:** run `mcode --version` and `mcode exec --help` via `terminal` (common path: `~/.local/bin/mcode`).
- **Auth:** sign in interactively once using `mcode login` (Mainland China) or `mcode login --region global` (International). Credentials are stored under `~/.minimax/` (`~/.minimax/auth` or `~/.minimax/auth.json`; overridable via `MINIMAX_DATA_DIR`).
- **Privacy rule:** verify auth by file presence only; never print raw tokens from `~/.minimax/auth` or `~/.minimax/auth.json`.

## How to Run

### Mode 1: One-Shot Headless `exec` (Preferred)

Always pass `--cwd`, `--output-format`, and `--prompt-mode coding` explicitly:

```
terminal(command="mcode exec --cwd /path/to/project --output-format stream-json --prompt-mode coding 'Add input validation tests for src/parser.ts'", workdir="/path/to/project", timeout=180)
```

For read-only audits or reviews, constrain the prompt explicitly and verify a
clean `git status --short` afterward:

```
terminal(command="mcode exec --cwd /path/to/project --output-format json --prompt-mode coding 'Review src/auth for token expiry edge cases without modifying any files'", workdir="/path/to/project", timeout=120)
```

Control reasoning effort for complex architecture or debugging tasks with
`--effort`:

```
terminal(command="mcode exec --cwd /path/to/project --output-format stream-json --prompt-mode coding --effort high 'Trace the deadlock in src/queue.py and propose a minimal fix'", workdir="/path/to/project", timeout=180)
```

### Mode 2: Background Run with Streaming JSON (Tasks > 30s)

```
terminal(command="mcode exec --cwd /path/to/project --output-format stream-json --prompt-mode coding 'Refactor the HTTP retry policy and run unit tests'", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 3: Interactive Session via PTY / `tmux`

Use interactive mode only when multi-turn terminal exploration is needed:

```
terminal(command="mcode", workdir="/path/to/project", background=true, pty=true)
# Send follow-ups via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common Subcommands & Flags

| Command / Flag | Purpose |
|----------------|---------|
| `mcode exec "<task>"` | Non-interactive headless execution subcommand |
| `--cwd <dir>` | Set the target working directory explicitly |
| `--output-format <text\|json\|stream-json>` | Select plain text, single JSON object, or NDJSON event stream |
| `--prompt-mode coding` | Select the coding-agent prompt profile |
| `--effort <level>` | Adjust reasoning effort for the run |
| `mcode login` | Sign in for Mainland China region |
| `mcode login --region global` | Sign in for international region |
| `--version` / `--help` | Print installed version or CLI usage |

### Authorization Boundaries

| Task Scope | Practice | When to Use |
|------------|----------|-------------|
| Read-only review / audit | Explicitly forbid edits and shell mutations in the prompt, then confirm clean `git status --short` | Code reviews, diagnostics, architecture audits, smoke tests |
| Workspace code changes | Pass explicit `--cwd` pointing at the authorized repo/worktree and inspect `git diff` afterward | Authorized feature implementation, bug fixes, test runs |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing MiniMax Code CLI to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.minimax/` | Default MiniMax Code CLI data directory (`MINIMAX_DATA_DIR` overrides) |
| `~/.minimax/auth` / `~/.minimax/auth.json` | Saved authentication state (never print contents) |

## Procedure

1. **Verify binary and auth.** Run `mcode --version` via `terminal`. Confirm `~/.minimax/auth` or `~/.minimax/auth.json` exists without printing secret contents.
2. **Verify task scope and `--cwd`.** Pin `--cwd` to the exact target project directory. For read-only reviews, explicitly state read-only constraints in the prompt.
3. **Launch `mcode exec`.** Use `--output-format json` for short one-shots (&lt; 30s) or `--output-format stream-json` with `background=true, notify_on_complete=true` for longer runs, monitoring via `process(action="poll"|"log")`.
4. **Verify results on disk.** Check exit code `0`, inspect modified files with `read_file` or `search_files`, and verify `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, commands verified, exit status, and any remaining risks.

## Pitfalls

1. **Do not invoke `mmx` instead of `mcode`.** `mmx` is MiniMax's multimodal media/search API CLI; always invoke `mcode` for coding tasks.
2. **Region mismatch during login.** Mainland China accounts use `mcode login`, whereas international accounts require `mcode login --region global`; auth errors often trace back to signing into the wrong region.
3. **Node.js version floor for npm installs.** `@minimax-ai/code` requires Node.js 22.19+; prefer the standalone installer if the host Node runtime is older.
4. **Bare `mcode` without `exec` or PTY hangs.** Always use `mcode exec` for non-interactive automation or `pty=true` for interactive sessions.
5. **Avoid concurrent write runs in one directory.** Isolate parallel runs in separate workdirs or user-approved git worktrees.

## Verification

Confirm CLI installation via `terminal`:

```
terminal(command="mcode --version && mcode exec --help", timeout=30)
```

Run a read-only live smoke test when signed in:

```
terminal(command="mcode exec --cwd /path/to/project --output-format json --prompt-mode coding 'Respond with exactly: MCODE_SMOKE_OK without modifying any files'", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON output parses cleanly and contains `MCODE_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
