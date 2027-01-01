---
title: "Kimi Code — Delegate coding to Kimi Code CLI (features, PR reviews)"
sidebar_label: "Kimi Code"
description: "Delegate coding to Kimi Code CLI (features, PR reviews)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Kimi Code

Delegate coding to Kimi Code CLI (features, PR reviews).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/kimi-code` |
| Path | `optional-skills/autonomous-ai-agents/kimi-code` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `Kimi`, `Moonshot`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Kimi Code CLI Skill

Delegate coding, refactoring, debugging, and long-context code-review tasks to
Moonshot AI's [Kimi Code CLI](https://code.kimi.com) (`kimi`, official
repository `https://github.com/MoonshotAI/kimi-code`) via `terminal` and
`process`. Kimi Code CLI supports non-interactive headless execution (`-p` /
`--prompt`) with `text` and `stream-json` output formats, `--yolo` unattended
tool execution, and interactive PTY sessions.

> **Repository migration note:** The legacy Python `MoonshotAI/kimi-cli`
> repository (`~/.kimi/`) is archived. Always install and target the current
> `MoonshotAI/kimi-code` CLI, which stores state under `~/.kimi-code/`
> (overridable via `KIMI_CODE_HOME`, with `~/.kimi/` kept only as legacy
> fallback on older installations).

## When to Use

- Delegating one-shot feature work, bug fixes, or refactoring to `kimi -p`.
- Running long-context repository audits or PR reviews with `kimi -p` and structured `stream-json` output.
- Supervising longer coding tasks asynchronously using `background=true` and `process`.
- Utilizing a Kimi Coding subscription or Moonshot API credentials in a local repository.

## Prerequisites

- **Install (`MoonshotAI/kimi-code`):**
  - macOS / Linux: download `https://code.kimi.com/kimi-code/install.sh` with `curl -fsSL`, inspect it, and run `bash install.sh`
  - Windows (PowerShell): download and inspect `https://code.kimi.com/kimi-code/install.ps1` and run it in PowerShell
  - npm: `npm install -g @moonshot-ai/kimi-code`
- **Verify binary:** run `kimi --version` and `kimi --help` via `terminal` (common path: `~/.local/bin/kimi`; `kimi-code` alias may also be present).
- **Auth (choose one):**
  - **Kimi Code sign-in:** run `kimi` interactively once to authenticate; credentials are saved in `~/.kimi-code/credentials/kimi-code.json` (or `$KIMI_CODE_HOME/credentials/kimi-code.json`).
  - **API key:** export `KIMI_API_KEY` or `MOONSHOT_API_KEY`.
- **Privacy rule:** check file presence or non-empty env vars only; never print secrets from `~/.kimi-code/credentials/kimi-code.json` or raw API keys.

## How to Run

### Mode 1: Read-Only Review & Analysis (Without `--yolo`)

For reviews, audits, and read-only questions, omit `--yolo` and explicitly
instruct read-only inspection so the workspace stays untouched:

```
terminal(command="kimi -p 'Read src/scheduler.py and list concurrency edge cases without modifying any files' --output-format text", workdir="/path/to/project", timeout=120)
```

### Mode 2: One-Shot Write Task (`-p` + `--yolo`)

When file edits and command execution in `workdir` are explicitly authorized:

```
terminal(command="kimi -p 'Fix the timezone parsing bug in src/time.py and add unit tests' --output-format stream-json --yolo", workdir="/path/to/project", timeout=180)
```

### Mode 3: Background Run with Streaming JSON (Tasks > 30s)

Use `--output-format stream-json` with `background=true, notify_on_complete=true`
so Hermes can track progress without blocking:

```
terminal(command="kimi -p 'Refactor the storage migration module and run pytest on tests/storage' --output-format stream-json --yolo", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 4: Interactive Session via PTY / `tmux`

Use interactive mode only when multi-turn terminal exploration is required:

```
terminal(command="kimi", workdir="/path/to/project", background=true, pty=true)
# Send follow-ups via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common CLI Flags

| Flag | Purpose |
|------|---------|
| `-p, --prompt <text>` | Non-interactive headless prompt; runs task and exits |
| `--output-format <text\|stream-json>` | Select plain text or newline-delimited JSON event output |
| `-y, --yolo` | Auto-approve tool calls without interactive confirmation |
| `--version` / `--help` | Print installed version or CLI usage |

### Authorization Boundaries

| Configuration | Capabilities | When to Use |
|---------------|--------------|-------------|
| `-p` without `--yolo` + read-only prompt | Avoids unattended write/command auto-approval | Code reviews, architecture summaries, read-only diagnostics, smoke tests |
| `-p --yolo` (`-y`) | Auto-approves file edits and shell commands in `workdir` | Opt-in only when the user explicitly authorizes automated edits and commands |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing Kimi Code to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.kimi-code/` | Primary Kimi Code CLI home directory (`KIMI_CODE_HOME` overrides) |
| `~/.kimi-code/credentials/kimi-code.json` | Saved OAuth / subscription credentials (never print contents) |
| `~/.kimi/` | Legacy archived `kimi-cli` directory (compatibility reference only) |

## Procedure

1. **Verify CLI version and auth.** Run `kimi --version` via `terminal` and confirm `~/.kimi-code/credentials/kimi-code.json` exists or `KIMI_API_KEY` / `MOONSHOT_API_KEY` is exported without echoing secrets.
2. **Enforce execution boundaries.** Omit `--yolo` and state read-only scope for reviews/audits; enable `--yolo` only when workspace edits and shell commands are authorized.
3. **Run headless `-p` with explicit `workdir`.** Use foreground `terminal` for short runs (&lt; 30s) or `--output-format stream-json` with `background=true, notify_on_complete=true` for longer work, monitoring via `process(action="poll"|"log")`.
4. **Verify results on disk.** Check exit code `0`, inspect changed files with `read_file` or `search_files`, and verify `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, verification commands run, exit status, and any remaining risks.

## Pitfalls

1. **Archived legacy `kimi-cli` vs current `kimi-code`.** Older Python installs from `MoonshotAI/kimi-cli` store state in `~/.kimi/` and can differ in CLI flags; check `kimi --version` and `kimi --help` if flags behave unexpectedly, and prefer `MoonshotAI/kimi-code` (`~/.kimi-code/`).
2. **`--yolo` grants unattended shell execution.** Reserve `-y` / `--yolo` for authorized tasks in scoped workspaces and inspect `git diff` afterward.
3. **Unattended prompts without `--yolo` cannot approve writes.** If an authorized coding task stalls waiting for approval in headless mode, rerun with `--yolo` or use an interactive `pty=true` session.
4. **Bare `kimi` without `-p` or PTY hangs.** Always pass `-p` for non-interactive automation or `pty=true` for interactive use.
5. **Keep parallel runs in separate directories.** Never run multiple write-enabled `kimi` processes concurrently in the same working tree.

## Verification

Confirm binary availability via `terminal`:

```
terminal(command="kimi --version && kimi --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="kimi -p 'Respond with exactly: KIMI_SMOKE_OK' --output-format text", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- Stdout includes `KIMI_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
