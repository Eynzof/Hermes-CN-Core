---
title: "Dsh — Delegate coding to DeepSeek Harness CLI (features, PRs)"
sidebar_label: "Dsh"
description: "Delegate coding to DeepSeek Harness CLI (features, PRs)"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Dsh

Delegate coding to DeepSeek Harness CLI (features, PRs).

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/autonomous-ai-agents/dsh` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Coding-Agent`, `DeepSeek`, `DSH`, `Headless`, `Code-Review`, `Refactoring`, `Automation` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`gemini-cli`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-gemini-cli.md), [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# DeepSeek Harness (dsh) Skill

Delegate coding, refactoring, debugging, and code-review tasks to DeepSeek
Harness (`dsh`) via `terminal` and `process`. The `dsh` CLI runs composed
plugin-bundle profiles — primarily `headless` for one-shot automation with
NDJSON progress events and resumable sessions, plus `web` and `acp` for
browser or IDE surfaces. It does not provide an interactive terminal REPL;
use `headless` with `--session-id` for multi-step follow-ups.

## When to Use

- Running one-shot coding, debugging, refactoring, or test-fixing tasks with `dsh headless`.
- Supervising multi-step repository work with structured `--json` event streams and `--session-id` continuation.
- Performing read-only diff reviews or codebase audits in an isolated workspace.
- Running parallel tasks across separate git worktrees when the user authorizes worktree creation.

## Prerequisites

- **Install:** `npm install -g @deepseek-ai/dsh`
- **Verify binary:** run `dsh --version` and `dsh headless --help` via `terminal`.
- **Auth for `headless`:** the shipped `headless` profile disables the GUI managed credential store (`credentials`, `authorization`, `deepseek-account`) and reads API keys in this order:
  1. Launch environment variables (e.g., `DEEPSEEK_API_KEY`)
  2. `<workdir>/.env`
  3. `$DSH_HOME/.env` (default `$DSH_HOME` is `~/.dsh`)
- **Empty env caveat:** an exported empty variable shadows the `.env` fallback; unset empty variables before invoking `dsh`.
- **Optional saved GUI credentials:** if the user configured credentials via `dsh` GUI (`$DSH_HOME/.credentials.yaml`) and wants `headless` to reuse them, pass a `--patch` YAML overlay that sets `disabled: false` on `credentials`, `authorization`, and `deepseek-account`.
- **Inspect active profile / model route:** run `dsh headless --dump-config` (or `--dump-default-config`) without booting an agent.

## How to Run

`dsh` launcher flags (`--profile`, `--patch`, `--from-default-profile`,
`--dump-*`) must appear **before** app flags. `dsh headless ...` is shorthand
for `dsh --profile headless ...`.

### One-Shot Headless Task (Preferred)

```
terminal(command="dsh headless --json --approval-policy never 'Add unit tests for the parser module'", workdir="/path/to/project", timeout=180)
```

For prompts containing newlines or diffs, pass input over stdin using `-` (or omit the positional task):

```
terminal(command="{ printf 'Review this diff for bugs and regressions:\n\n'; git diff origin/main...HEAD; } | dsh headless --json --approval-policy never -", workdir="/path/to/project", timeout=180)
```

Note: when a positional task is provided, `dsh headless` ignores stdin. Put the full prompt in stdin when piping.

### Background Run with NDJSON Monitoring (Tasks > 30s)

```
terminal(command="dsh headless --json --permission-mode workspace-write --approval-policy never 'Refactor retry logic and run the test suite'", workdir="/path/to/project", background=true, notify_on_complete=true)
# Monitor with:
process(action="poll", session_id="<id>")
process(action="log", session_id="<id>")
process(action="kill", session_id="<id>")
```

### Resuming a Session

Capture `sessionId` from the opening `{"type":"session","sessionId":"session-..."}` JSON line, review the changes, and continue from the **same working directory**:

```
terminal(command="dsh headless --json --session-id session-<uuid> --permission-mode workspace-write --approval-policy never 'Fix the edge case in empty input handling'", workdir="/path/to/project", timeout=180)
```

### Git Worktree Supervision (Shared `.git` Metadata)

```
terminal(command="git_dir=$(git rev-parse --path-format=absolute --git-common-dir) && dsh headless --json --permission-mode workspace-write --approval-policy never --add-dir \"$git_dir\" 'Fix failing tests in tests/parser'", workdir="/path/to/worktree", timeout=240)
```

`--add-dir` applies only to the current invocation and must be repeated when resuming with `--session-id`.

### Overriding Model or Profile Config via `--patch`

`dsh headless` does not take a `--model` flag directly; model selection comes
from `@deepseek-ai/dsh-agent-default-model` in the composed profile. To
override it for a single run without modifying `$DSH_HOME/profiles/`, create a
small YAML patch file with `write_file` and pass `--patch` **before** app flags:

```yaml
- name: '@deepseek-ai/dsh-agent-default-model'
  config:
    provider: deepseek
    model: deepseek-chat
```

```
terminal(command="dsh --profile headless --patch ./model-override.yml --json --approval-policy never 'Summarize module boundaries'", workdir="/path/to/project", timeout=120)
```

## Quick Reference

### Launcher Flags (`dsh [--profile] <name> [launcher-flags] [app-args...]`)

| Flag / Subcommand | Purpose |
|-------------------|---------|
| `dsh <profile>` / `dsh --profile <name>` | Boot a profile under `$DSH_HOME/profiles/<name>` (shipped: `headless`, `web`, `acp`, `sdk`, `sdk-preset`, `sdk-minimal`, `cua-mcp`) |
| `--patch <path>` | Extra YAML patch overlay applied after the profile layer (repeatable; must precede app args) |
| `--from-default-profile <template>` | Reset a custom profile from a shipped template before booting |
| `--dump-config` | Print the composed profile config tree and exit without booting |
| `--dump-default-config` | Print bundle layers only (omits user layer and `--patch`) |
| `--dump-config-schema` | Print JSON Schema for profile entries and patches without mounting |
| `dsh plugin --profile <name> <pnpm-args>` | Manage profile plugins via pnpm |
| `dsh --version` / `-V` | Print installed `dsh` version |

### Headless App Flags (`dsh headless [options] [task...]`)

| Flag | Purpose |
|------|---------|
| `[task...]` / `-` | Task prompt text; omit or pass lone `-` to read from stdin |
| `--json` | Emit newline-delimited JSON events on stdout; keep `dsh:` diagnostics on stderr |
| `--session-id <id>` | Adopt and continue a persisted Session in the same working directory |
| `--permission-mode <preset>` | Select a permission preset for this run (built-in: `workspace-write`, `danger-full-access`; `read-only` / `auto` if configured) |
| `--approval-policy <ask\|never>` | Approval behavior after preset selection; use `never` in unattended headless runs |
| `--add-dir <path>` | Allow an additional physical absolute directory under `workspace-write` (repeatable) |
| `-h, --help` | Print the `headless` profile's own flags and examples |

### Permission & Authorization Boundaries

| Preset / Policy | Scope | When to Use |
|-----------------|-------|-------------|
| `--permission-mode workspace-write --approval-policy never` | Writes limited to `workdir` (plus `--add-dir` paths); out-of-sandbox escalations rejected instead of stalling | Default for automated coding tasks |
| `--permission-mode read-only --approval-policy never` (or explicit read-only prompt) | Inspection and review without modifying files | Code reviews, architecture audits, diagnostics |
| `--permission-mode danger-full-access --approval-policy never` | Full host file/shell access without sandbox or prompts | Opt-in only when explicitly authorized inside an isolated container/VM, or when host sandboxing blocks required tools |

> **Dangerous git operations — the user decides; never auto-execute.**
> `git worktree add` / `git worktree remove`, branch creation/switching, `git commit`,
> `git push`, and PR creation/merge are high-risk operations. Get the user's explicit
> approval before running them or instructing `dsh` to commit/push/open PRs.
> A git worktree isolates file edits only — it is not a filesystem, network, or credential sandbox.

### `--json` Event Vocabulary & Exit Codes

| Event `type` | Key Fields | Notes |
|--------------|------------|-------|
| `session` | `sessionId`, `cwd` | Emitted first; save `sessionId` for `--session-id` resume |
| `status` | `phase` (`turn_start`, `step_start`, `step_end`, `turn_end`), `turn`, `step`, `usage`, `reason` | Token usage appears on `step_end` when complete |
| `thinking` / `text` | `text` | Emitted at step commit points (not per token); capped at 8 KiB (`truncated: true`) |
| `tool_call` | `callId`, `tool`, `input` | Arguments parsed when JSON-safe, else raw string |
| `tool_result` | `callId`, `status` (`completed` \| `error`), `result`, `error` | `completed` means the tool returned; an inner shell command can still exit nonzero |
| `final` | `sessionId`, `reason`, `text` | Lossless final answer (exempt from 8 KiB / 32 KiB caps) |
| `error` | `message` | Emitted on usage or outside-turn driver failures (no `final` follows) |

- **Exit code `0`:** final `turn/end` completed (`final.reason.kind === "completed"`).
- **Exit code `1`:** usage error, driver failure, abort, in-turn error, or unclosed turn.

## Procedure

1. **Check availability and auth.** Run `dsh --version` via `terminal`. Confirm required credentials (e.g., `DEEPSEEK_API_KEY` or `$DSH_HOME/.env`) are present without printing secret values.
2. **Choose permission boundary.** For reviews/audits, enforce read-only scope. For code changes, default to `--permission-mode workspace-write --approval-policy never` in the target `workdir`.
3. **Launch `dsh headless --json`.** Use foreground `terminal` for short tasks (&lt; 30s) or `background=true, notify_on_complete=true` for longer work. Monitor background runs via `process(action="poll"|"log")`.
4. **Verify completion strictly.** Require **both** process exit code `0` **and** `final.reason.kind === "completed"`. Inspect changed files with `read_file` / `search_files` and `git diff` via `terminal`.
5. **Iterate if needed.** Resume the exact session with `--session-id <sessionId>` from the same `workdir`, repeating `--permission-mode`, `--approval-policy`, and any `--add-dir` grants.
6. **Report outcomes.** Summarize changed files, verification commands run, exit results, and the `sessionId` for any follow-up.

## Pitfalls

1. **Launcher flag ordering matters.** Flags like `--patch` must come before app flags (`--json`, `--permission-mode`); the first unrecognized token hands all remaining argv to the app.
2. **Headless has no interactive approval channel.** With `--approval-policy ask` (default on `workspace-write`), calls requiring human escalation cannot be answered interactively. Pass `--approval-policy never` for unattended runs so denied escalations surface cleanly.
3. **Headless ignores GUI credentials by default.** The shipped `headless` profile disables `credentials`, `authorization`, and `deepseek-account`. Missing `DEEPSEEK_API_KEY` fails even when the GUI is signed in unless restored via `--patch`.
4. **Positional task suppresses stdin.** Never combine a positional prompt with piped stdin expecting concatenation; put the whole prompt in stdin and pass `-`.
5. **In-turn errors still emit `final`.** A well-formed NDJSON stream ending with `final` can still represent a failed run — always check both exit code and `final.reason`.
6. **Session resume is strictly scoped.** `--session-id` refuses sessions created in a different `workdir`, subagent sessions, unknown IDs, or sessions with a different agent preset.
7. **`desktop` profile is reserved.** `dsh desktop` is owned by the DeepSeek Harness desktop app and rejected by the CLI.
8. **Per-event truncation in `--json`.** Strings and keys outside `final` are capped at 8 KiB and lines at 32 KiB (`truncated: true`); rely on `final.text` and on-disk workspace files for complete output.
9. **Reasoning goes to stderr in plain mode.** Without `--json`, reasoning streams to stderr while stdout prints only the final answer; prefer `--json` for clean programmatic parsing.

## Verification

Run a read-only smoke check via `terminal` (without mutating repository files):

```
terminal(command="dsh --version && dsh headless --help", timeout=30)
```

For an end-to-end live check when credentials are configured:

```
terminal(command="dsh headless --json --approval-policy never 'Respond with exactly: DSH_SMOKE_OK'", workdir="/path/to/project", timeout=60)
```

Success criteria:
- Exit code is `0`.
- Opening NDJSON line has `"type":"session"` with a `sessionId`.
- Closing NDJSON line has `"type":"final"`, `"reason":{"kind":"completed"}`, and `"text"` containing `DSH_SMOKE_OK`.
