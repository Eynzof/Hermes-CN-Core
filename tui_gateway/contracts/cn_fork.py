"""CN fork wire surface (Hermes-CN-Core): methods and events the CN Desktop speaks that upstream does not.

Kept in one topic module so a merge sees the fork's additions in one place. Fields the fork adds to
upstream methods/events live on the upstream models themselves (marked ``CN fork``).
"""

from __future__ import annotations

from .base import Payload, Result
from .common import ProfileParams, SessionParams
from .prompt_voice import PromptSubmitResult
from .registry import event, method


# ── provider connectivity (P-036 / P-086) ─────────────────────────────────────────────────────


class ProviderListingParams(ProfileParams):
    """``methods_complete`` provider.probe / provider.models: ``provider`` slug (any non-empty placeholder
    for a custom provider), optional ``api_key`` / ``base_url`` overrides (else PROVIDER_REGISTRY / saved
    config), ``api_mode="anthropic_messages"`` for Anthropic-protocol relays."""

    provider: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    api_mode: str | None = None
    timeout_ms: int | None = None
    session_id: str | None = None


class ProviderProbeResult(Result):
    """Failures are data (``ok: false`` + ``error_kind``: auth / timeout / http / network), not RPC errors."""

    ok: bool
    latency_ms: int
    model_count: int
    sample_models: list[str]
    status_code: int | None = None
    error: str | None = None
    error_kind: str | None = None


class ProviderModelsResult(Result):
    ok: bool
    models: list[str]
    model_count: int
    status_code: int | None = None
    error: str | None = None
    error_kind: str | None = None


method("provider.probe", params=ProviderListingParams, result=ProviderProbeResult,
       doc="CN: connectivity check against a provider's /models endpoint (settings \"test connection\").")
method("provider.models", params=ProviderListingParams, result=ProviderModelsResult,
       doc="CN: full model-id list from a provider's /models endpoint, fetched backend-side (LAN providers).")


# ── regenerate / edit (P-097) ─────────────────────────────────────────────────────────────────


class SessionRegenerateParams(SessionParams):
    pass


class SessionRegenerateResult(PromptSubmitResult):
    regenerated: bool
    removed: int
    text: str


method("session.regenerate", params=SessionRegenerateParams, result=SessionRegenerateResult,
       doc="CN: drop the last exchange and re-run the same user message (one busy check).")


class SessionEditParams(SessionParams):
    row_id: int
    text: str
    keep_original: bool | None = None
    branch_name: str | None = None
    truncate_before_user_ordinal: int | None = None
    rebind_survivor_row_ids: list[int] | None = None


class SessionEditOriginal(Result):
    stored_session_id: str | None = None
    title: str | None = None
    message_count: int | None = None


class SessionEditResult(PromptSubmitResult):
    edited: bool
    original: SessionEditOriginal | None = None


method("session.edit", params=SessionEditParams, result=SessionEditResult,
       doc="CN: edit user message row_id and resend it (optionally keeping the original in a branch).")


# ── retry-now immediate backoff wake (P-208) ──────────────────────────────────────────────────


class SessionRetryNowParams(SessionParams):
    pass


class SessionRetryNowResult(Result):
    ok: bool
    woke: bool


method("session.retry_now", params=SessionRetryNowParams, result=SessionRetryNowResult,
       doc="CN: immediately wake a session parked in API retry backoff without interrupting the turn.")


# ── events ────────────────────────────────────────────────────────────────────────────────────


class _OpenPayload(Payload):
    model_config = Payload.model_config | {"extra": "allow"}


class TurnPhasePayload(_OpenPayload):
    """``server._emit_turn_phase`` (P-096 / P-208): the agent's ``phase_callback`` info plus a display text."""

    phase: str
    text: str | None = None
    at: float | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    retry_in_s: float | None = None
    retry_at_ms: int | None = None
    can_retry_now: bool | None = None
    reason: str | None = None


class ToolCallsCommittedPayload(Payload):
    """``agent_callbacks._tool_calls_committed`` (P-041): an assistant tool-call message was committed."""

    role: str | None = None
    finish_reason: str | None = None
    tool_call_ids: list[str | None] | None = None
    has_content: bool | None = None


class DelegationCliPayload(_OpenPayload):
    """``tui_gateway/cli_delegation.py`` (P-047): background CLI delegation lifecycle / output batches;
    the key set is owned by the tracker."""


event("turn.phase", TurnPhasePayload, doc="CN: the running turn moved to a new phase (thinking, tool, compacting, …).")
event("assistant.tool_calls_committed", ToolCallsCommittedPayload,
      doc="CN: the assistant's tool-call message was committed (ids of the calls about to run).")
event("delegation.cli.started", DelegationCliPayload, doc="CN: a background CLI delegation started.")
event("delegation.cli.output", DelegationCliPayload, doc="CN: coalesced output of a background CLI delegation.")
event("delegation.cli.completed", DelegationCliPayload, doc="CN: a background CLI delegation finished.")
