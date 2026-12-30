"""Session-owned swarm dispatch preferences. The context variable is only a plugin mirror."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from pathlib import Path


class SwarmTrigger(Enum):
    MANUAL = "manual"
    TASK = "task"
    TOOL = "tool"


class SwarmLevel(Enum):
    OFF = "off"
    SWARM = "swarm"
    ZERG = "zerg"


def normalize_swarm_level(raw) -> str | None:
    if isinstance(raw, SwarmLevel):
        return raw.value
    return {"off": "off", "0": "off", "false": "off", "swarm": "swarm",
            "1": "swarm", "true": "swarm", "on": "swarm", "zerg": "zerg"}.get(str(raw).strip().lower())


def default_swarm_level(config: dict) -> str:
    section = config.get("swarm")
    return (normalize_swarm_level(section.get("default_mode")) if isinstance(section, dict) else None) or "off"


def swarm_status_text(level: str, trigger: SwarmTrigger | None = None) -> str:
    """Render the command reply in the current profile without changing the wire value."""
    from agent.i18n import t

    status = t(f"gateway.swarm.status_{level}")
    if trigger is None:
        return status
    source = t(f"gateway.swarm.trigger_{trigger.value}")
    return f"{status} ({source})"


def parse_swarm_command(name: str, arg: str) -> tuple[SwarmLevel | None, str]:
    """A missing level is a status query. Match whole switches only, preserving prompt case."""
    prompt = arg.strip()
    word = prompt.lower()
    if word in ("", "status"):
        return None, ""
    if word == "off":
        return SwarmLevel.OFF, ""
    if name == "swarm" and word in ("swarm", "zerg"):
        return SwarmLevel(word), ""
    return SwarmLevel(name), "" if word == "on" else prompt


class SwarmMode:
    """One instance per conversation, including when its next turn runs on a different thread."""

    _active_trigger: ContextVar[SwarmTrigger | None] = ContextVar("swarm_trigger", default=None)
    _owner: ContextVar[SwarmMode | None] = ContextVar("swarm_owner", default=None)

    def __init__(self, level: SwarmLevel = SwarmLevel.OFF, trigger: SwarmTrigger = SwarmTrigger.MANUAL):
        self._level = SwarmLevel(level)
        self._trigger = trigger if self.is_active else None

    def enter(self, trigger: SwarmTrigger, level: SwarmLevel = SwarmLevel.SWARM) -> None:
        # A repeated enter keeps its original lifetime (legacy nested-enter contract).
        self.set_level(level, self._trigger or trigger)

    def set_level(self, level: SwarmLevel, trigger: SwarmTrigger = SwarmTrigger.MANUAL) -> None:
        self._level = SwarmLevel(level)
        self._trigger = trigger if self.is_active else None
        if self.is_active or self._owner.get() is self:
            self._owner.set(self if self.is_active else None)
            self._active_trigger.set(self._trigger)

    def exit(self) -> None:
        self.set_level(SwarmLevel.OFF)

    @property
    def level(self) -> SwarmLevel:
        return self._level

    @property
    def is_active(self) -> bool:
        return self._level != SwarmLevel.OFF

    @property
    def trigger(self) -> SwarmTrigger | None:
        return self._trigger

    @property
    def should_auto_exit(self) -> bool:
        return self._trigger in (SwarmTrigger.TASK, SwarmTrigger.TOOL)

    def level_name(self) -> str:
        return self._level.value

    def trigger_name(self) -> str:
        return self._trigger.value if self._trigger else "inactive"

    # Legacy template accessors. Only the reminder registry injects guidance.
    def _inject_enter_reminder(self) -> str | None:
        return _legacy_reminder("enter")

    def _inject_exit_reminder(self) -> str | None:
        return _legacy_reminder("exit")


def _legacy_reminder(action: str) -> str | None:
    try:
        path = Path(__file__).with_name(f"swarm-mode-{action}-reminder.md")
        return path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return None


@contextmanager
def swarm_turn_context(agent):
    """Bind even an inactive agent: worker threads and nested turns may inherit another session."""
    mode = getattr(agent, "swarm_mode", None) if not getattr(agent, "_delegate_depth", 0) else None
    owner = SwarmMode._owner.set(mode)
    trigger = SwarmMode._active_trigger.set(mode.trigger if mode else None)
    try:
        yield
    finally:
        SwarmMode._active_trigger.reset(trigger)
        SwarmMode._owner.reset(owner)
        # A task armed on this very thread may have exited while the mirror was rebound.
        if mode is not None and SwarmMode._owner.get() is mode:
            SwarmMode._active_trigger.set(mode.trigger)
            if not mode.is_active:
                SwarmMode._owner.set(None)
