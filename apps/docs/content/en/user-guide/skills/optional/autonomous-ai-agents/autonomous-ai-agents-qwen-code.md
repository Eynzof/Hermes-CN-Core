---
title: "Qwen Code — Delegate coding to Qwen Code CLI (features, PR reviews)"
sidebar_label: "Qwen Code"
description: "Delegate coding to Qwen Code CLI (features, PR reviews)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Qwen Code

Delegate coding to Qwen Code CLI (features, PR reviews).

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/autonomous-ai-agents/qwen-code` |
| Path | `optional-skills/autonomous-ai-agents/qwen-code` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `Qwen`, `Alibaba`, `Refactoring`, `Code-Review`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`dsh`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-dsh.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`opencode`](../../optional/autonomous-ai-agents/autonomous-ai-agents-opencode.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Qwen Code Skill

Delegate coding, refactoring, debugging, and code-review tasks to Alibaba's
[Qwen Code](https://github.com/QwenLM/qwen-code) (`qwen`) via `terminal` and
`process`. Qwen Code supports non-interactive headless prompts (`-p`) with
`text`, `json`, and `stream-json` outputs, fine-grained `--approval-mode`
boundaries (`plan`, `default`, `auto-edit`, `auto`, `yolo`), and interactive
PTY sessions.

## When to Use

- Delegating one-shot feature implementation, bug fixes, or refactoring to `qwen -p`.
- Running structured diff reviews or codebase audits with `--approval-mode plan --output-format json`.
- Monitoring longer unattended runs with `--output-format stream-json` and `background=true`.
- Leveraging Qwen OAuth or Alibaba Cloud Bailian Coding Plan models in a local workspace.

## Prerequisites

- **Install:**
  - Global npm: `npm install -g @qwen-code/qwen-code@latest`
  - Mainland China standalone installer: download `https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.sh` with `curl -fsSL`, inspect it, and run `bash install-qwen-standalone.sh`.
- **Verify binary:** run `qwen --version` and `qwen --help` via `terminal` (common path: `~/.local/bin/qwen`).
- **Auth (choose one):**
  - **Qwen OAuth:** run `qwen` interactively once to sign in; credentials are stored in `~/.qwen/oauth_creds.json` under `~/.qwen/`.
  - **API key:** export `DASHSCOPE_API_KEY` (Alibaba Cloud DashScope / Bailian) or `OPENAI_API_KEY` (OpenAI-compatible endpoint).
- **Privacy rule:** never print raw tokens from `~/.qwen/oauth_creds.json` or raw API key values.

## How to Run

### Mode 1: Read-Only Inspection (`--approval-mode plan`)

Use `plan` mode for code reviews, architecture analysis, and diagnostics so
writes and shell mutations are blocked:

```
terminal(command="qwen -p 'Explain the caching strategy in src/store.ts and flag race conditions' --approval-mode plan --output-format json", workdir="/path/to/project", timeout=120)
```

### Mode 2: Scoped File Edits (`--approval-mode auto-edit`)

Use `auto-edit` when file edits should proceed automatically while keeping
arbitrary shell execution gated:

```
terminal(command="qwen -p 'Add null-safety checks to src/parser.ts' --approval-mode auto-edit --output-format stream-json", workdir="/path/to/project", timeout=180)
```

### Mode 3: Full Autonomous Background Run (`--approval-mode yolo`)

For longer multi-step coding and test tasks (> 30s) when explicitly
authorized, stream NDJSON events in the background:

```
terminal(command="qwen -p 'Refactor retry backoff logic and run unit tests' --output-format stream-json --approval-mode yolo", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Mode 4: Interactive PTY via `tmux`

Use interactive mode only when multi-turn exploration is needed:

```
terminal(command="tmux new-session -d -s qwen-work -x 140 -y 40")
terminal(command="tmux send-keys -t qwen-work 'cd /path/to/project && qwen' Enter")
terminal(command="sleep 5 && tmux capture-pane -t qwen-work -p -S -40")
# Clean up when finished:
terminal(command="tmux kill-session -t qwen-work")
```

Always inspect the pane with `tmux capture-pane` before confirming prompts;
never send blind timed `Enter` keystrokes.

## Quick Reference

### Common CLI Flags

| Flag | Purpose |
|------|---------|
| `-p <prompt>` | Non-interactive headless prompt; runs once and exits |
| `--output-format <fmt>` | Output mode: `text`, `json`, or `stream-json` (NDJSON events) |
| `--approval-mode <mode>` | Tool approval policy: `plan`, `default`, `auto-edit`, `auto`, or `yolo` |
| `--yolo` | Shorthand for `--approval-mode yolo` (auto-approve all tool calls) |
| `--version` / `--help` | Print installed version or full CLI usage |

### Approval Mode Boundaries

| Mode | Capabilities | When to Use |
|------|--------------|-------------|
| `--approval-mode plan` | Read-only inspection and planning; blocks edits and shell commands | Code reviews, security audits, smoke tests |
| `--approval-mode auto-edit` | Auto-approves workspace file edits while gating non-edit shell actions | Scoped edits where shell commands should remain restricted |
| `--approval-mode yolo` / `--yolo` | Auto-approves all edits and shell commands without confirmation | Opt-in only when full autonomy is explicitly authorized for `workdir` |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Obtain the user's explicit
> approval before running them or instructing Qwen Code to commit, push, or open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### Config & State Paths

| Path | Purpose |
|------|---------|
| `~/.qwen/` | Qwen Code configuration and session state directory |
| `~/.qwen/oauth_creds.json` | Saved OAuth session credentials (never print contents) |

## Procedure

1. **Verify CLI and auth readiness.** Run `qwen --version` via `terminal`. Confirm `~/.qwen/oauth_creds.json` exists or `DASHSCOPE_API_KEY` / `OPENAI_API_KEY` is configured without printing secret values.
2. **Select the least-privileged `--approval-mode`.** Use `plan` for reviews, `auto-edit` for scoped file edits, or `yolo` only with explicit authorization for edits and shell commands.
3. **Launch `qwen -p` with structured output.** Use `--output-format json` for short one-shots (&lt; 30s) or `--output-format stream-json` with `background=true, notify_on_complete=true` for longer runs, monitoring via `process(action="poll"|"log")`.
4. **Verify results.** Check exit code `0`, inspect modified files using `read_file` or `search_files`, and verify `git diff` plus tests via `terminal`.
5. **Clean up and report.** Kill any `tmux` session if interactive mode was used, then report changed files, test outcomes, and remaining risks.

## Pitfalls

1. **Unattended `default` mode stalls or denies writes.** Without a TTY to approve prompts, `default` mode cannot confirm mutating calls. Always pass an explicit `--approval-mode` (`plan`, `auto-edit`, or `yolo`).
2. **Do not confuse Hermes DashScope credentials with Qwen Code OAuth.** Qwen Code reads `~/.qwen/oauth_creds.json` or exported `DASHSCOPE_API_KEY` / `OPENAI_API_KEY` independently of Hermes's own model provider settings.
3. **Bare `qwen` without `-p` or PTY hangs.** Always use `-p` for automation or `pty=true` / `tmux` for interactive sessions.
4. **Avoid parallel writes in one directory.** Isolate concurrent write-enabled Qwen Code jobs in separate workdirs or user-approved git worktrees.
5. **Always clean up `tmux` sessions.** Orphaned `tmux` sessions hold open files and memory until killed.

## Verification

Confirm CLI installation via `terminal`:

```
terminal(command="qwen --version && qwen --help", timeout=30)
```

Run a read-only live smoke test when credentials are configured:

```
terminal(command="qwen -p 'Respond with exactly: QWEN_SMOKE_OK' --approval-mode plan --output-format json", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- JSON output parses cleanly and contains `QWEN_SMOKE_OK`.
- Working tree remains unmodified (`git status --short` is unchanged).
