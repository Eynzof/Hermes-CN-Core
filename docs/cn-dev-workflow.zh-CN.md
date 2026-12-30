# Hermes CN 开发流程（双仓协作与分支规范）

## 1. 分支真源与开发前预检

Hermes CN 的需求与修复常同时横跨两个仓库，**不要直接在保护主干上修改**：

- **Core（`Eynzof/Hermes-CN-Core`）**：当前默认与生产主分支为 **`release/v1.0-stable`**（承载 `v1.0.3` 及全部 `runtime-v1.0.3-cn.*` 正式发版；旧 `main` 仅作历史存档基线，日常社区版改动**严禁**再基于旧 `main` 开发或提 PR）。
- **Desktop（`Eynzof/Hermes-CN-Desktop`）**：唯一主分支为 **`main`**。

动手前先同步远端并为每条任务开独立 `git worktree`（禁止在共享目录反复 `git checkout`）：

```bash
# Core：基于 origin/release/v1.0-stable 开独立 worktree
git -C <core-repo> fetch origin
git -C <core-repo> worktree add ../wt/core-<topic> -b cn/P-xxx-<topic> origin/release/v1.0-stable

# Desktop：基于 origin/main 开独立 worktree
git -C <desktop-repo> fetch origin
git -C <desktop-repo> worktree add ../wt/desktop-<topic> -b <type>/<topic> origin/main
```

- 分支命名：Core 行为补丁用 `cn/P-xxx-*`（并在 `FORK_NOTES.md` 登记），文档/维护用 `docs/*`、`chore/*`，纯上游回馈用 `upstream-pr/*`；Desktop 沿用 Conventional 风格。
- 所有 `gh` 命令务必显式带 `--repo Eynzof/Hermes-CN-Core`（或 `Eynzof/Hermes-CN-Desktop`），PR 目标 base 明确指向 `release/v1.0-stable`（Core）或 `main`（Desktop）。

## 2. 验证与收尾流程

1. **Core 本地校验**：运行针对性单测 `scripts/run_tests.sh <tests/...>` 与全套阻塞静态检查 `python scripts/check`。
2. **Desktop 本地校验**：运行 `pnpm verify`（涉及核心布局/壳层/E2E 时补跑 `pnpm verify:e2e` 或 `pnpm verify:merge`）。
3. **提交与 PR 门禁**：commit → push → 开 PR → 盯 GitHub Actions 必过门禁全绿（Core `release/v1.0-stable` 为 `All required checks pass (v2)`；Desktop `main` 为 `web test & typecheck`，高危布局/E2E 路径自动触发 `e2e`）。
