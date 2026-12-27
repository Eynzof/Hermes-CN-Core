"""Shared artifact lifecycle event formatting and gateway WS broadcast helpers."""

from __future__ import annotations

import logging
from typing import Any

_log = logging.getLogger(__name__)

ARTIFACT_EVENTS: tuple[str, ...] = ("artifact.created", "artifact.updated", "artifact.deleted")


def artifact_event_payload(detail: dict[str, Any]) -> dict[str, Any]:
    """Build the canonical ``ArtifactEventPayload`` dict from an artifact detail or summary."""
    return {
        "slug": detail["slug"],
        "title": detail["title"],
        "kind": detail["kind"],
        "source": detail["source"],
        "current_version": int(detail["current_version"]),
        "session_id": detail.get("session_id"),
        "updated_at": detail["updated_at"],
    }


def emit_artifact_event(event_name: str, detail: dict[str, Any]) -> None:
    """Broadcast an artifact lifecycle event over the gateway WS bus, silently skipping when inactive."""
    payload = artifact_event_payload(detail)
    try:
        from tui_gateway.server import (
            _broadcast_global_event,  # health: allow PLC0415 -- avoid importing gateway server at CLI startup
        )
    except ImportError:
        return
    try:
        _broadcast_global_event(event_name, payload)
    except (RuntimeError, ValueError, TypeError, OSError):
        _log.debug("artifact WS broadcast skipped for %s", event_name, exc_info=True)
