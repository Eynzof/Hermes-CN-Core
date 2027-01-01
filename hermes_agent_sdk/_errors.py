"""Exceptions raised by ``hermes_agent_sdk``."""

from __future__ import annotations

from typing import Any


class SDKError(RuntimeError):
    """Base class for every error raised by the scriptable agent SDK."""


class SessionClosedError(SDKError):
    """The session was closed (or its underlying agent already shut down)."""


class TurnFailedError(SDKError):
    """A prompt turn ended with ``failed=True`` (provider error, billing, policy block, ...)."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        detail = result.get("error") or result.get("final_response") or "agent turn failed"
        super().__init__(str(detail))
