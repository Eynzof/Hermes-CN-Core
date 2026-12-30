"""Swarm is scoped to the parent and the current wire message."""
from asyncio import CancelledError
from contextvars import Context, copy_context
from types import SimpleNamespace

import pytest

from agent.swarm_mode import SwarmLevel, SwarmMode, SwarmTrigger, normalize_swarm_level
from agent.swarm_reminder import SwarmReminderProvider


@pytest.mark.parametrize("raw, expected", [
    ("off", "off"), (" ZERG ", "zerg"), ("swarm", "swarm"), (True, "swarm"), ("on", "swarm"),
    ("true", "swarm"), (1, "swarm"), (False, "off"), ("false", "off"), (0, "off"), ("maybe", None),
    ("", None), (None, None), ([], None),
])
def test_normalization(raw, expected):
    assert normalize_swarm_level(raw) == expected


def test_instance_state_survives_thread_hops_and_a_second_session():
    one, two = SwarmMode(), SwarmMode()
    one.enter(SwarmTrigger.MANUAL)
    try:
        assert not two.is_active and two.level_name() == "off"
        assert Context().run(one.level_name) == "swarm"
        two.enter(SwarmTrigger.TASK, SwarmLevel.ZERG)
        assert copy_context().run(SwarmMode._active_trigger.get) is SwarmTrigger.TASK
        assert one.trigger_name() == "manual"
        one.exit()
        assert two.level is SwarmLevel.ZERG and two.should_auto_exit
        assert SwarmMode._active_trigger.get() is SwarmTrigger.TASK
        two.enter(SwarmTrigger.MANUAL, SwarmLevel.SWARM)
        assert two.level is SwarmLevel.SWARM
        two.set_level(SwarmLevel.ZERG)
        assert not two.should_auto_exit
        two.set_level(SwarmLevel.OFF)
        assert two.trigger is None and not two.is_active
    finally:
        one.exit()
        two.exit()


def test_parent_only_and_convergence(monkeypatch):
    from run_agent import AIAgent
    from agent.subagents import spawn

    mode, provider = SwarmMode(), SwarmReminderProvider()
    agent = SimpleNamespace(swarm_mode=mode, valid_tool_names={"delegate_task"}, _delegate_depth=0)
    assert not provider.get_reminders(agent, 1)
    mode.enter(SwarmTrigger.MANUAL)
    try:
        first, = provider.get_reminders(agent, 1)
        assert first.type == "swarm_mode" and "delegate_task(tasks=" in first.content and "5" in first.content
        mode.set_level(SwarmLevel.ZERG)
        second, = provider.get_reminders(agent, 1)
        assert "0 worker slots" in second.content and "read-only" in second.content
        agent._delegate_depth = 1
        assert not provider.get_reminders(agent, 1)
        agent._delegate_depth = 0
        agent.valid_tool_names.clear()
        assert not provider.get_reminders(agent, 1)
        agent.valid_tool_names.add("delegate_task")
        agent._active_children = [object()]
        short, = provider.get_reminders(agent, 1)
        assert len(short.content) < 220 and "verify" in short.content
        agent._active_children.clear()
        monkeypatch.setattr(spawn, "delegate_task", lambda **kw: '{"error":"spawning paused"}')
        AIAgent._dispatch_delegate_task(agent, {"goal": "inspect"})
        assert provider.get_reminders(agent, 2)[0].content == second.content
        monkeypatch.setattr(spawn, "delegate_task", lambda **kw: '{"status":"completed"}')
        AIAgent._dispatch_delegate_task(agent, {"action": "list"})
        assert provider.get_reminders(agent, 2)[0].content == second.content
        AIAgent._dispatch_delegate_task(agent, {"tasks": [{"goal": "inspect"}]})
        assert provider.get_reminders(agent, 3)[0].content == short.content
        provider.on_turn_end(agent)
        assert mode.is_active and provider.get_reminders(agent, 2)[0].content == second.content
    finally:
        mode.exit()


def test_swarm_never_bypasses_plugin_approval(monkeypatch):
    from hermes_cli import lifecycle, plugins

    monkeypatch.setattr(lifecycle, "invoke_hook", lambda *a, **kw: [{"action": "block", "message": "veto"}])
    mode = SwarmMode()
    mode.enter(SwarmTrigger.MANUAL)
    try:
        for tool in ("delegate_task", "agent_swarm"):
            assert plugins.get_pre_tool_call_directive(tool, {}) == ("block", "veto")
    finally:
        mode.exit()


@pytest.mark.parametrize("failure", [InterruptedError, RuntimeError, CancelledError])
def test_task_exits_even_on_early_failure(monkeypatch, failure):
    from agent import conversation_loop
    from agent.reminder_registry import ReminderRegistry

    registry = ReminderRegistry()
    registry.register_system_provider(SwarmReminderProvider())
    mode = SwarmMode()
    mode.enter(SwarmTrigger.TASK, SwarmLevel.ZERG)
    changes = []
    agent = SimpleNamespace(swarm_mode=mode, _reminder_registry=registry,
                            _swarm_mode_changed=lambda: changes.append(mode.level_name()))

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(conversation_loop, "_run_conversation_turn", fail)
    with pytest.raises(failure):
        conversation_loop.run_conversation(agent, "go")
    assert not mode.is_active and changes == ["off"]
    assert SwarmMode._active_trigger.get() is None


def test_turn_binding_masks_other_sessions_and_restores_parent_after_child():
    from agent.swarm_mode import swarm_turn_context

    parent = SwarmMode(SwarmLevel.SWARM)
    other = SwarmMode(SwarmLevel.ZERG, SwarmTrigger.TASK)
    with swarm_turn_context(SimpleNamespace(swarm_mode=parent)):
        assert SwarmMode._active_trigger.get() == SwarmTrigger.MANUAL
        with swarm_turn_context(SimpleNamespace(swarm_mode=other)):
            assert SwarmMode._active_trigger.get() == SwarmTrigger.TASK
        with swarm_turn_context(SimpleNamespace(swarm_mode=parent, _delegate_depth=1)):
            assert SwarmMode._active_trigger.get() is None
        assert SwarmMode._active_trigger.get() == SwarmTrigger.MANUAL
    assert SwarmMode._active_trigger.get() is None
