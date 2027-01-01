---
title: "Zcode — Delegate coding to Z Code CLI (GLM coding, edits, PRs)"
sidebar_label: "Zcode"
description: "Delegate coding to Z Code CLI (GLM coding, edits, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Zcode

Delegate coding to Z Code CLI (GLM coding, edits, PRs).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/zcode` |
| Path | `optional-skills/autonomous-ai-agents/zcode` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `ZCode`, `Zhipu`, `GLM`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Z Code (zcode) Skill

Delegate coding, refactoring, debugging, and code-review tasks to Zhipu AI /
Z.ai [Z Code](https://zcode.z.ai) (`zcode`, source repository
`https://github.com/zai-org/ZCode`) via `terminal` and `process`. Z Code
provides a non-interactive `-p` mode with structured `--json` output, explicit
workspace targeting (`--cwd`), session resumption (`-c` / `--resume`), and
`plan` / `edit` / `yolo` execution modes.

## When to Use

- Delegating one-shot GLM coding, bug-fix, or test-authoring tasks to `zcode -p`.
- Running structured code reviews or architecture analyses with `--mode plan --json`.
- Attaching specific context files (`--attach`) or resuming prior Z Code sessions (`-c` / `--resume`).
- Supervising longer coding runs asynchronously via `background=true` and `process`.

## Prerequisites

- **Official distribution & install:**
  - Z Code's primary official distribution is the desktop ADE at `https://zcode.z.ai` (or macOS `brew install --cask zcode`).
  - There is currently **no official standalone prebuilt npm CLI package**; the CLI source lives in `apps/zcode-cli` of `https://github.com/zai-org/ZCode` and can be built from source (`pnpm install && pnpm --filter @zcode/cli build`).
  - Third-party community npm wrappers (such as `zcode-app-cli` or `zcode-community-cli`) are unofficial; always point users to `https://zcode.z.ai` and `https://github.com/zai-org/ZCode` as the official sources.
- **Verify binary:** run `zcode --version` and `zcode --help` via `terminal` (common path: `~/.local/bin/zcode`).
- **Auth (choose one):**
  - **Configured Z Code profile:** `~/.zcode/v2/provider_config.json` (and `~/.zcode/cli/setting.json`) created via Z Code setup.
  - **API key environment variables:** export `ZAI_API_KEY` or `ZHIPU_API_KEY`.
- **Privacy rule:** never read or print raw API keys or tokens from `~/.zcode/v2/provider_config.json`; verify auth by file presence or non-empty environment variables only.

## How to Run

### Mode 1: Read-Only Inspection (`--mode plan`)

In `-p` mode, Z Code defaults to `--mode yolo`. Always pass `--mode plan` for
reviews, diagnostics, and read-only exploration:

```
terminal(command="zcode -p 'Review src/api for error-handling gaps' --mode plan --json --cwd /path/to/project", workdir="/path/to/project", timeout=120)
```

Attach specific files for focused review with `--attach`:

```
terminal(command="zcode -p 'Audit these config files for unsafe defaults' --mode plan --json --cwd /path/to/project --attach config.yaml --attach deploy.yaml", workdir="/path/to/project", timeout=120)
```

### Mode 2: Scoped File Edits (`--mode edit`) & Full Auto (`--mode yolo`)

For scoped edits in an authorized repository:

```
terminal(command="zcode -p 'Add input validation to src/parser.ts' --mode edit --json --cwd /path/to/project", workdir="/path/to/project", timeout=180)
```

For longer tasks (> 30s) requiring both edits and test/build execution, run in
the background with `background=true, notify_on_complete=true`:

```
terminal(command="zcode -p 'Fix failing parser tests and verify the suite passes' --mode yolo --json --cwd /path/to/project", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Session Continuation (`-c` / `--resume`)

Continue the most recent session or resume a specific session ID in the same
workspace:

```
terminal(command="zcode -c -p 'Add regression tests for the empty-input case' --mode edit --json --cwd /path/to/project", workdir="/path/to/project", timeout=180)
terminal(command="zcode --resume <session-id> -p 'Tighten error messages' --mode edit --json --cwd /path/to/project", workdir="/path/to/project", timeout=180)
```

### Interactive Sessions via PTY / `tmux`

Use interactive mode only when multi-turn terminal interaction is required:

```
terminal(command="zcode --cwd /path/to/project", workdir="/path/to/project", background=true, pty=true)
# Monitor with process(action="log", session_id="<id>") and terminate with process(action="kill", session_id="<id>")
```

## Quick Reference

### Common CLI Flags

| Flag | Purpose |
|------|---------|
| `-p <prompt>` | Non-interactive headless prompt; runs task and exits (defaults to `--mode yolo`) |
| `--json` | Emit structured JSON output on stdout |
| `--cwd <dir>` | Set the target working directory explicitly |
| `--mode <plan\|edit\|yolo>` | Control execution autonomy: read-only `plan`, scoped `edit`, or full `yolo` |
| `--attach <file>` | Attach file context to the prompt (repeatable) |
| `-c` | Continue the most recent Z Code session |
| `--resume <id>` | Resume a specific saved session by ID |
| `--version` / `--help` | Print version or CLI usage |

### Execution Mode Boundaries

| Mode | Capabilities | When to Use |
|------|--------------|-------------|
| `--mode plan` | Read-only planning and analysis; blocks workspace modifications | Code reviews, architecture audits, safe smoke tests |
| `--mode edit` | Scoped file editing within the target workspace | Targeted refactors and code changes where shell autonomy should stay bounded |
| `--mode yolo` | Full autonomous edits and command execution (default under `-p`) | Opt-in only when the user explicitly authorizes automated edits and shell commands |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing Z Code to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.zcode/cli/setting.json` | Z Code CLI settings |
| `~/.zcode/v2/provider_config.json` | Provider configuration and credentials (never print contents) |

## Procedure

1. **Verify CLI availability and auth.** Run `zcode --version` via `terminal`. Confirm `~/.zcode/v2/provider_config.json` exists or `ZAI_API_KEY` / `ZHIPU_API_KEY` is set without echoing secrets.
2. **Explicitly set `--mode`.** Never rely on the implicit `-p` default (`yolo`) for read-only work; pass `--mode plan` for reviews, `--mode edit` for scoped edits, or `--mode yolo` only with explicit authorization.
3. **Run with `--json` and `--cwd`.** Use foreground `terminal` for short runs (&lt; 30s) and `background=true, notify_on_complete=true` for longer tasks, monitoring via `process(action="poll"|"log")`.
4. **Verify results on disk.** Check exit code `0`, inspect modified files with `read_file` or `search_files`, and run `git diff` plus tests via `terminal`.
5. **Continue or report.** Follow up with `-c` or `--resume <id>` if needed, then summarize files changed, verification results, and remaining risks.

## Pitfalls

1. **`-p` defaults to `--mode yolo`.** Omitting `--mode` on a review prompt lets Z Code modify files or run commands automatically; always specify `--mode plan` for read-only tasks.
2. **Official vs community installation.** Do not claim a third-party community npm package is the official installer; link `https://zcode.z.ai` and `https://github.com/zai-org/ZCode` (`apps/zcode-cli`) for official installs and source builds.
3. **Never inspect `provider_config.json` plaintext in logs.** `~/.zcode/v2/provider_config.json` can hold API keys; check existence/non-empty size only.
4. **Pass `--cwd` consistently across resumed sessions.** Match the original `--cwd` and `workdir` when continuing with `-c` or `--resume`.
5. **Isolate parallel sessions.** Do not run multiple write-enabled `zcode` instances concurrently in the same directory.

## Verification

Confirm CLI installation via `terminal`:

```
terminal(command="zcode --version && zcode --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="zcode -p 'Respond with exactly: ZCODE_SMOKE_OK' --mode plan --json --cwd /path/to/project", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON output parses cleanly and includes `ZCODE_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
