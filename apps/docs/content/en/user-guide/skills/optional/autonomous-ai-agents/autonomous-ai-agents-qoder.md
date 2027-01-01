---
title: "Qoder — Delegate coding to Qoder CLI (features, PRs, Alibaba)"
sidebar_label: "Qoder"
description: "Delegate coding to Qoder CLI (features, PRs, Alibaba)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Qoder

Delegate coding to Qoder CLI (features, PRs, Alibaba).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/qoder` |
| Path | `optional-skills/autonomous-ai-agents/qoder` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `Qoder`, `Alibaba`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`qwen-code`](../../optional/autonomous-ai-agents/autonomous-ai-agents-qwen-code.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Qoder CLI Skill

Delegate coding, refactoring, debugging, and code-review tasks to Alibaba
Cloud's [Qoder CLI](https://qoder.com) (`qodercli`, Mainland China site
`https://qoder.cn`, docs `https://docs.qoder.com`) via `terminal` and
`process`. Since May 2026, Alibaba's former Tongyi Lingma CLI was upgraded and
merged into Qoder CLI. Qoder CLI supports non-interactive headless execution
(`-p`), structured `--output-format stream-json` output, and unattended
`--yolo` permission bypass.

## When to Use

- Delegating one-shot feature implementation, bug fixes, or refactoring to `qodercli -p`.
- Running structured codebase audits or diff reviews with `--output-format stream-json`.
- Supervising longer coding tasks asynchronously via `background=true` and `process`.
- Leveraging Alibaba Cloud Qoder / Qoder CN accounts and multi-model routing in a local workspace.

## Prerequisites

- **Install:**
  - Mainland China: download `https://qoder.com.cn/install` with `curl -fsSL`, inspect it, and run `bash install`
  - International: download `https://qoder.com/install` with `curl -fsSL`, inspect it, and run `bash install`
  - Windows (PowerShell): download and inspect `https://qoder.com/install.ps1` and run it in PowerShell
  - npm: `npm install -g @qoder-ai/qodercli`
- **Verify binary:** run `qodercli --version` and `qodercli --help` via `terminal` (preferred binary name: `qodercli`, common path `~/.local/bin/qodercli`; some installs also provide a `qoder` alias).
- **Auth (choose one):**
  - **Personal Access Token (recommended for headless/CI):** export `QODER_PERSONAL_ACCESS_TOKEN`, `QODERCN_PERSONAL_ACCESS_TOKEN`, or `QODER_PERSONAL_ACCESS_TOKEN_FILE`.
  - **Interactive login:** run `qodercli` interactively once; session metadata is stored in `~/.qoder/` (overridable via `QODER_CONFIG_DIR`).
- **Privacy rule:** never print raw PAT values or credential files under `~/.qoder/`.

## How to Run

### Mode 1: Read-Only Inspection (Without `--yolo`)

For reviews, diagnostics, and read-only questions, omit `--yolo` and state a
read-only scope explicitly:

```
terminal(command="qodercli -p 'Audit src/payments for error handling and idempotency issues without editing files' --output-format stream-json", workdir="/path/to/project", timeout=120)
```

### Mode 2: One-Shot Write Task (`-p` + `--yolo`)

When edits and command execution in `workdir` are explicitly authorized:

```
terminal(command="qodercli -p 'Implement retry backoff in src/client.ts and update unit tests' --output-format stream-json --yolo", workdir="/path/to/project", timeout=180)
```

### Mode 3: Background Run with Streaming JSON (Tasks > 30s)

Use `--output-format stream-json` with `background=true, notify_on_complete=true`
so Hermes can monitor live progress without blocking:

```
terminal(command="qodercli -p 'Refactor the webhook signature verifier and run the test suite' --output-format stream-json --yolo", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 4: Interactive Session via PTY / `tmux`

Use interactive mode only when multi-turn terminal exploration is needed:

```
terminal(command="qodercli", workdir="/path/to/project", background=true, pty=true)
# Submit input via process(action="submit", session_id="<id>", data="...")
# Terminate cleanly via process(action="kill", session_id="<id>")
```

## Quick Reference

### Common CLI Flags

| Flag | Purpose |
|------|---------|
| `-p <prompt>` | Non-interactive headless prompt; runs task and exits |
| `--output-format stream-json` | Emit newline-delimited JSON progress events on stdout |
| `--yolo` / `--dangerously-skip-permissions` | Bypass permission prompts (equivalent to `--permission-mode bypass_permissions`) |
| `--permission-mode <mode>` | Explicit permission mode (e.g., `bypass_permissions` for unattended automation) |
| `--version` / `--help` | Print installed version or CLI usage |

### Permission Boundaries

| Configuration | Capabilities | When to Use |
|---------------|--------------|-------------|
| `-p` without `--yolo` + read-only prompt | Avoids bypassing permission prompts for mutating calls | Code reviews, diagnostics, smoke tests |
| `--yolo` / `--dangerously-skip-permissions` | Auto-approves all edits and shell commands (`bypass_permissions`) | Opt-in only when full workspace automation is explicitly authorized |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing Qoder CLI to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & Auth Variables

| Path / Env Var | Purpose |
|----------------|---------|
| `~/.qoder/` | Default Qoder CLI config and session directory (`QODER_CONFIG_DIR` overrides) |
| `QODER_PERSONAL_ACCESS_TOKEN` | Headless Personal Access Token for international Qoder |
| `QODERCN_PERSONAL_ACCESS_TOKEN` | Headless Personal Access Token for Qoder CN (`qoder.cn`) |
| `QODER_PERSONAL_ACCESS_TOKEN_FILE` | Path to a file containing a Personal Access Token |

## Procedure

1. **Verify binary and auth.** Run `qodercli --version` via `terminal`. Confirm a PAT env var is set or `~/.qoder/` has an active login session without printing tokens.
2. **Choose permission scope.** Keep read-only audits free of `--yolo`; pass `--yolo` only when workspace edits and shell commands are authorized.
3. **Run `qodercli -p` with `--output-format stream-json`.** Use foreground `terminal` for short runs (&lt; 30s) or `background=true, notify_on_complete=true` for longer work, monitoring via `process(action="poll"|"log")`.
4. **Inspect output and repository diff.** Verify exit code `0`, read changed files via `read_file` or `search_files`, and check `git diff` plus tests via `terminal`.
5. **Report concrete outcomes.** Summarize changed files, commands verified, exit status, and remaining risks.

## Pitfalls

1. **Prefer `qodercli` over `qoder`.** Always invoke `qodercli` explicitly to avoid ambiguity with desktop launchers or aliases, and verify via `qodercli --version`.
2. **International vs CN region auth.** Match `QODER_PERSONAL_ACCESS_TOKEN` (international `qoder.com`) vs `QODERCN_PERSONAL_ACCESS_TOKEN` (Mainland China `qoder.cn`) to the account region where the user signed up.
3. **`--yolo` enables `bypass_permissions`.** Never treat a git worktree as a sandbox; review `git diff` after every autonomous run.
4. **Bare `qodercli` without `-p` or PTY hangs.** Always pass `-p` for non-interactive calls or `pty=true` for interactive sessions.
5. **Do not run parallel write jobs in one directory.** Isolate concurrent delegations in separate workdirs or user-approved git worktrees.

## Verification

Confirm CLI installation via `terminal`:

```
terminal(command="qodercli --version && qodercli --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="qodercli -p 'Respond with exactly: QODER_SMOKE_OK' --output-format stream-json", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- Output stream includes `QODER_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
