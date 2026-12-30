---
title: "Swarm It — 蜂群模式将复杂任务拆分给多个子 Agent 并行处理（swarm it、zerg it、蜂群开火）"
sidebar_label: "Swarm It"
description: "蜂群模式将复杂任务拆分给多个子 Agent 并行处理（swarm it、zerg it、蜂群开火）"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Swarm It

蜂群模式将复杂任务拆分给多个子 Agent 并行处理（swarm it、zerg it、蜂群开火）.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/autonomous-ai-agents/swarm-it` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof) + Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `delegation`, `parallel`, `swarm`, `zerg`, `蜂群模式` |
| Related skills | [`hermes-agent`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-hermes-agent.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Swarm It Skill

Coordinate parallel work and verify what comes back. Keep permissions, approvals
and the configured runtime limits in force throughout.

## When to Use

Use for “swarm it”, “蜂群模式”, “并行拆给子 agent”, “zerg it” or “蜂群开火”.
First check that the request has at least two genuinely independent parts.
Answer simple questions, make tiny single-file edits under 30 lines and run
serial steps directly. Clarify missing requirements before assigning work.

## Prerequisites

Check that `delegate_task` is available. If unavailable, disclose that the
work will run serially. Never invent agents or report simulated results.

## How to Run

Use `delegate_task(tasks=[...])` once per wave. Give each task one measurable
goal, relevant inputs and boundaries in its `context`. For example, when
adding a parser option with an agreed interface, submit these tasks together.

```json
{
  "tasks": [
    {
      "goal": "Implement the agreed parser option and return the diff.",
      "context": "Owned paths: src/parser.py. Do not touch: tests or shared interfaces."
    },
    {
      "goal": "Cover valid and malformed input. Return cases and test commands.",
      "context": "Owned paths: tests/test_parser.py. Do not touch: src or fixtures."
    }
  ]
}
```

## Quick Reference

- **Swarm** — dispatch independent parts first, up to five at once. Keep
  coordination, shared changes and integration on the main agent.
- **Zerg** — reserve zero worker slots for the coordinator. Run read-only
  reconnaissance, disjoint implementation, then independent read-only review.
  Scale to available work, typically 8–10 workers for large tasks.
- Always respect `delegation.max_concurrent_children` and lower user limits.
- “降并发” or “swarm a little bit less” means suspend new dispatches, collect
  running work and halve the next wave unless the user gives an exact limit.

## Procedure

1. Identify inputs, dependencies, expected outputs and a check for each part.
2. Assign one writer per path. Use separate worktrees for concurrent writes.
   Keep shared interfaces with the coordinator. Serialize conflicting edits.
3. Check outstanding work before sending another wave. Use
   `delegate_task(action="list")` to check running children.
4. Inspect the outputs, integrate changes in order and rerun the relevant
   checks together. Assign follow-ups only for specific unresolved gaps.

## Pitfalls

Never bypass approvals, raise privilege or enable nested delegation to fill
slots. A dispatch receipt only confirms submission. A request to stop means
stop new dispatches, request cancellation of the owned tasks and verify state.

## Verification

Check files with `read_file`, run tests with `terminal` and verify research
against primary sources. Report verified completions with their evidence.
List running, failed, interrupted and unverified work separately.
