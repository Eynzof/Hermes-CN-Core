"""[CN-fork] P-242. One logical model call, shared by the main and auxiliary retry loops."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from agent.reasoning.cache import Key, Route, VerifiedCache
from agent.reasoning.rejections import Rejection
from agent.reasoning.wire import Action, apply, corresponds, effort, fingerprint, projection
from agent.reasoning_effort import (
    EFFORT_LADDER, OPENAI_COMPAT_WIRE_EFFORTS, V41_OVERRIDES, clamp_effort, requested_effort,
)

VERIFIED = VerifiedCache[Action]()


def intent(config: Any) -> str:
    """Unset, explicitly disabled, and explicitly graded requests never share an entry."""
    if isinstance(config, dict) and config.get("enabled") is False:
        return "none"
    value = requested_effort(config)
    if value in EFFORT_LADDER:
        return value
    return f"custom-{hash(value)}" if value else "unset"


def _replacement(fact, sent, allowed, v41):
    if fact.conflict:
        return None
    levels = tuple(lvl for lvl in fact.levels if lvl != "none" and lvl in allowed)
    if sent == "none":
        if not fact.required and (not levels or "none" in fact.levels):
            return None
        return min(levels, key=EFFORT_LADDER.index) if levels else "low"
    if not levels or not sent or sent in levels:
        return None
    return clamp_effort(sent, levels, V41_OVERRIDES if v41 or fact.v41 else None)


@dataclass
class Recovery:
    """An Action is provisional until the caller accepts a complete, non-empty response."""

    key: Key
    action: Action | None = None
    sent: dict = field(default_factory=dict)
    tried: set[int] = field(default_factory=set)
    retries: int = 0
    delivered: bool = False
    pending: bool = False
    exhausted: bool = False
    measure: Callable = field(default=projection, repr=False)

    @classmethod
    def start(cls, route: Route, requested: str, body: dict, *, measure=projection) -> Recovery:
        controls = measure(body, route)
        key = Key(route, requested, fingerprint(controls))
        return cls(key, VERIFIED.get(key) if controls else None, controls, measure=measure)

    def prepare(self, body: dict, *, project=apply) -> dict:
        """Apply after provider defaults and middleware. Never send the same repair twice."""
        result = project(body, self.key.route, self.action) if self.action else body
        self.sent = self.measure(result, self.key.route)
        shape = fingerprint(self.sent)
        if self.pending and shape in self.tried and self.action and self.action.level:
            # The native builder cannot express this level. Skip straight to omission.
            self.action = Action(keep_toggle=self.action.keep_toggle)
            result = project(body, self.key.route, self.action)
            self.sent = self.measure(result, self.key.route)
            shape = fingerprint(self.sent)
        if self.pending and shape in self.tried:
            self.exhausted = True
            raise NoDistinctRequest()
        self.tried.add(shape)
        self.pending = False
        return result

    def reject(self, fact: Rejection, *, cancelled=False, allowed=OPENAI_COMPAT_WIRE_EFFORTS,
               v41=False) -> bool:
        if self.action is not None:
            VERIFIED.discard(self.key, self.action)
        if (self.delivered or cancelled or self.exhausted or self.retries >= 2
                or not corresponds(fact, self.sent)):
            return False
        if self.action is not None and not self.action.level and not self.action.context_only:
            return False
        level = None
        if not self.retries and fact.field != "reasoning.context":
            level = _replacement(fact, effort(self.sent) or self.key.requested, allowed, v41)
        keep = self.key.route.provider == "deepseek" and "effort" in fact.field and not fact.conflict
        self.action = Action(level, fact.field == "reasoning.context", keep)
        self.retries += 1
        self.pending = True
        return True

    def accept(self) -> None:
        if self.action and self.retries and not self.pending and not self.exhausted:
            VERIFIED.put(self.key, self.action)


class NoDistinctRequest(ValueError):
    """An execution middleware or a native adapter re-created an already rejected wire."""
    status_code = 400
    body = {"error": {"param": "reasoning_effort"}}

    def __init__(self):
        super().__init__("The endpoint rejected the available reasoning settings.")
