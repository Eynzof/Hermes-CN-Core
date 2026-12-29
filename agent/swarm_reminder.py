"""Model-facing dispatch guidance, only on the current turn's request copy."""

from agent.swarm_mode import SwarmLevel
from agent.system_reminder import SystemReminder, SystemReminderProvider

_SWARM = """Swarm mode. Coordinate first. For non-trivial work with at least two independent
streams (multiple files or modules, research angles, implementation and tests), dispatch
parallel subagents on the first pass with delegate_task(tasks=[...]). Aim for up to 5
concurrent tasks, always within max_concurrent_children. Keep the critical path and
integration yourself. Handle trivial Q&A, tiny single-file edits (<30 lines), and serial
work directly. Clarify ambiguous requests before dispatch.
Give each child a concrete goal, expected evidence, and explicit “Owned paths” and
“Do not touch” boundaries in its context. Keep writable paths disjoint. Preserve all
permission and approval requirements. Verify returned claims against actual files, test
results or sources. Count only verified work as complete. Report failures and gaps."""

_ZERG = """Zerg mode. As coordinator occupy 0 worker slots. Decompose substantial work
aggressively with delegate_task(tasks=[...]). Run parallel waves: read-only reconnaissance,
implementation with disjoint file ownership, then independent read-only verification.
Scale each wave to the useful independent work, up to max_concurrent_children (typically
8–10). Respect dependencies and reduce concurrency on request. Handle trivial tasks
directly and clarify ambiguity first. Never manufacture busywork.
In every child's context specify “Owned paths”, “Do not touch”, and required evidence.
Isolate concurrent writers in separate worktrees and integrate shared changes serially.
Never escalate permissions or approvals automatically. Check actual diffs, commands,
test results and sources before counting completions. Report outstanding or failed
tasks separately from verified results."""

_CONVERGE = ("Subagents already dispatched or returned. Synthesize and verify real outputs. "
             "Dispatch another wave only for concrete remaining gaps. Never duplicate in-flight work.")


def _has_children(agent) -> bool:
    if getattr(agent, "_active_children", None):
        return True
    # Background children detach from _active_children. The roster also fences
    # durable lineage by session database, so a same-named foreign session cannot count.
    from tools import delegate_tool_registry
    if not delegate_tool_registry._active_subagents:
        return False
    from gateway.session_ancillary import subagent_records
    return bool(subagent_records(agent))


class SwarmReminderProvider(SystemReminderProvider):
    def get_reminders(self, agent, api_call_count: int) -> list[SystemReminder]:
        mode = getattr(agent, "swarm_mode", None)
        if (not mode or not mode.is_active or getattr(agent, "_delegate_depth", 0)
                or "delegate_task" not in (getattr(agent, "valid_tool_names", None) or ())):
            return []
        dispatched = api_call_count > 1 and getattr(agent, "_swarm_delegated_this_turn", False)
        content = _ZERG if mode.level is SwarmLevel.ZERG else _SWARM
        if dispatched or _has_children(agent):
            content = _CONVERGE
        return [SystemReminder(type="swarm_mode", content=content)]

    def on_turn_end(self, agent) -> None:
        agent._swarm_delegated_this_turn = False
        mode = getattr(agent, "swarm_mode", None)
        if mode and mode.should_auto_exit:
            mode.exit()
            if callback := getattr(agent, "_swarm_mode_changed", None):
                callback()
