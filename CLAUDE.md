# CLAUDE.md

This file is the **fork-specific orientation layer** for coding agents (Claude Code, Codex, Gemini, etc.) working in `Eynzof/Hermes-CN-Core`. For core architecture, module layout, and per-directory invariants, read **[`AGENTS.md`](./AGENTS.md)** (the root hub) and the relevant area `AGENTS.md` from its Routing Table — do not duplicate those deep rules here.

## Fork & Branch Model (Read First)

- **Repository**: `Eynzof/Hermes-CN-Core` (Chinese-community fork of `NousResearch/hermes-agent`). The Python package is still `hermes-agent` and CLI is `hermes`.
- **Active production & default branch**: **`release/v1.0-stable`**.
  - **All CN fork PRs MUST branch from and target `release/v1.0-stable`** (legacy `main` is an archived baseline — never open routine CN PRs against `main` or against `NousResearch/hermes-agent`).
  - Always pass `--repo Eynzof/Hermes-CN-Core` explicitly to `gh` commands so `gh` never targets upstream by mistake.
  - Never merge `upstream/main` directly into `release/v1.0-stable`; upstream syncs use dedicated `chore/sync-*` PRs.
- **Patch tracking**: Every fork-specific behavioral change uses a `[CN-fork] P-NNN` prefix and must be registered in [`FORK_NOTES.md`](./FORK_NOTES.md) (read it before touching `hermes_cli/web_server.py`, `tui_gateway/`, or `OPTIONAL_ENV_VARS`).
- **`apps/desktop/` is NOT the CN Desktop app**: `apps/desktop/` is upstream's untouched Electron shell. The CN Tauri desktop lives in [`Eynzof/Hermes-CN-Desktop`](https://github.com/Eynzof/Hermes-CN-Desktop) (`main`).
- **Frozen runtime packaging**: The `cn-desktop` extra in `pyproject.toml` is the source of truth for PyInstaller runtime builds. Build locally by default. `release-runtime.yml` is dispatch-only for candidates and recovery (see `docs/RUNTIME_RELEASES.md`). Frozen runtimes cannot lazy-install; any desktop-exposed backend (web, anthropic, mcp, feishu/钉钉/企微/微信, SOCKS proxy, etc.) must be pre-bundled there. Published `runtime-v*` releases auto-mirror to CNB (`sync-runtime-to-cnb.yml`).

## Dual-Repo Workflow & Verification

Full dual-repo worktree setup and PR checklist live in [`docs/cn-dev-workflow.zh-CN.md`](./docs/cn-dev-workflow.zh-CN.md).

```bash
# Always use the test wrapper (enforces CI parity: unset API keys, TZ=UTC, C.UTF-8, isolation)
scripts/run_tests.sh <tests/path/test_file.py>

# Blocking lint / health / docs checks (identical to CI)
python scripts/check
```

## Non-Negotiable Invariants (Summary — Details in `AGENTS.md`)

1. **Prompt caching is sacred**: Never mutate past context, swap toolsets, or rebuild system prompts mid-conversation (except context compression).
2. **Never hardcode `~/.hermes`**: Use `get_hermes_home()` / `display_hermes_home()` (`HX001`) and bind profile scope explicitly outside turns (`HX002`+).
3. **Hermetic tests & behavior contracts**: Tests must never touch real `~/.hermes/`; write invariant/behavior tests, not change-detectors.
4. **Dependency pinning**: Keep upper bounds / lockfile in sync (`uv lock`) after changing `pyproject.toml`.
