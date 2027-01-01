"""Bounded process-local memory of *successful* reasoning repairs."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
import time
from typing import Callable, Generic, TypeVar

from hermes_cli.config_backend import config_cache_version_or_none
from hermes_cli.route_identity import normalize_route_base_url
from hermes_constants import hermes_home_key


@dataclass(frozen=True)
class Route:
    profile: int
    provider: str
    endpoint: int
    mode: str
    model: str
    account: int
    version: int


def route(provider, base_url, mode, model, credential=None) -> Route:
    """Use opaque in-process identities even for URLs containing userinfo, path keys or queries."""
    home = hermes_home_key()
    version = hash(config_cache_version_or_none(Path(home) / "config.yaml"))
    return Route(hash(home), str(provider or ""), hash(normalize_route_base_url(base_url)),
                 str(mode or "chat_completions"), str(model or ""), hash(str(credential or "")), version)


@dataclass(frozen=True)
class Key:
    route: Route
    requested: str
    controls: int


T = TypeVar("T")


class VerifiedCache(Generic[T]):
    """Reads affect recency only. Expiry runs from the last verified repair, never a hit."""

    def __init__(self, capacity: int = 256, ttl: float = 1800, clock: Callable = time.monotonic):
        self._capacity = capacity
        self._ttl = ttl
        self._clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[Key, tuple[float, T]] = OrderedDict()

    def get(self, key: Key) -> T | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            deadline, value = entry
            if deadline <= self._clock():
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return value

    def put(self, key: Key, action: T) -> None:
        with self._lock:
            self._entries[key] = (self._clock() + self._ttl, action)
            self._entries.move_to_end(key)
            if len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def discard(self, key: Key, action: T) -> None:
        # A concurrent success may already have replaced the rejected decision.
        with self._lock:
            entry = self._entries.get(key)
            if entry and entry[1] is action:
                del self._entries[key]


# A reconnect may construct a new agent for the same session. Hold only opaque identifiers.
_announced: OrderedDict[int, None] = OrderedDict()
_notice_lock = Lock()


def first_notice(session, key: Key, applied: str | None) -> bool:
    r = key.route
    identity = hash((session, r.profile, r.provider, r.endpoint, r.mode, r.model, r.account, key.requested, applied))
    with _notice_lock:
        if identity in _announced:
            _announced.move_to_end(identity)
            return False
        _announced[identity] = None
        if len(_announced) > 1024:
            _announced.popitem(last=False)
        return True
