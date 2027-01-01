"""Parser for the ``compression`` config section (``agent/agent_init.py``).

Split out of the agent-init facade to keep it under the file-size ratchet; the facade imports the
function back, and this module late-imports the facade's helpers inside the function so the
import direction at module load time stays one-way.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # annotation only; the runtime import lives inside the function (one-way import)
    from agent.agent_init import CompressionSettings


def _clamped_config_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _oneshot_prune_context_length(agent, context_length: int | None) -> int | None:
    if isinstance(context_length, int) and context_length > 0:
        return context_length
    configured = getattr(agent, "_config_context_length", None)
    if isinstance(configured, int) and configured > 0:
        return configured
    try:  # cached metadata only — never probes an endpoint from config parsing
        from agent.model_metadata import get_cached_context_length
        return get_cached_context_length(getattr(agent, "model", "") or "", getattr(agent, "base_url", "") or "")
    except Exception:  # health: allow BLE001 -- unreadable cache simply keeps the small-window default
        return None


def _parse_compression_config(agent, _agent_cfg, context_length: int | None = None) -> CompressionSettings:
    """Parse the ``compression`` section. Defaults here MUST match DEFAULT_CONFIG."""
    from agent.agent_init import (
        DEFAULT_CONFIG, CompressionSettings, _cfg_dict, _cfg_flag, _compression_codex_settings,
        _compression_threshold, _parse_config_int, _positive_int, cfg_get, is_truthy_value,
    )
    cfg = _cfg_dict(_agent_cfg, "compression")
    from agent.oneshot_footprint import agent_is_oneshot, oneshot_prune_thresholds
    threshold, autoraise_notice_enabled = _compression_threshold(agent, cfg)
    soft_threshold = _clamped_config_float(cfg.get("soft_threshold", 0.60), 0.60, 0.05, 0.98)
    hard_threshold = _clamped_config_float(cfg.get("hard_threshold", 0.92), 0.92, 0.05, 0.98)
    soft_no_retrieval = _clamped_config_float(
        cfg.get("soft_threshold_no_retrieval", 0.85), 0.85, 0.05, 0.98)
    ledger_max_tokens = max(50, min(4000, _parse_config_int(cfg.get("ledger_max_tokens", 500), 500)))
    lean_user_budget = max(1000, min(200_000, _parse_config_int(
        cfg.get("lean_user_messages_budget_chars", 8000), 8000)))
    # Plain int()/float() coercions raise on garbage; evaluated up front, in config order.
    target_ratio = float(cfg.get("target_ratio", 0.20))
    protect_last = int(cfg.get("protect_last_n", 20))
    # max_attempts: retry rounds before "max compression attempts reached"; some sessions
    # need >3 (incompressible tool schemas). Default 3, floor 1, cap 10.
    max_attempts = _parse_config_int(cfg.get("max_attempts", 3), 3)
    if max_attempts < 1:
        max_attempts = 3
    # threshold_tokens: absolute cap (lower of ratio threshold and this); clamped to the window at
    # apply-time. Explicit null is the ratio-only opt-out and stays None.
    threshold_tokens = cfg.get("threshold_tokens", cfg_get(DEFAULT_CONFIG, "compression", "threshold_tokens"))
    if threshold_tokens is not None:
        threshold_tokens = _positive_int(threshold_tokens)
    # Non-system head messages to protect (system prompt is always protected); 0 is a
    # legitimate "system prompt + summary + tail".
    protect_first = max(0, int(cfg.get("protect_first_n", 3)))
    checkpoint_required = is_truthy_value(cfg.get("checkpoint_required"), default=False)
    from agent.conversation_compression_checkpoint import _refuse_checkpoint_required_on_codex_app_server
    _refuse_checkpoint_required_on_codex_app_server(checkpoint_required, getattr(agent, "api_mode", None))
    app_server_auto, responses_native, compact_threshold = _compression_codex_settings(cfg)
    # Opt-in idle compaction: compact up front when a session resumes after this many
    # seconds idle (0 = disabled). Consumed by build_turn_context().
    idle_compact_after_seconds = max(0, int(cfg.get("idle_compact_after_seconds", 0)))
    raw_prepare_ahead = cfg.get("prepare_ahead", "auto")
    if isinstance(raw_prepare_ahead, str) and raw_prepare_ahead.strip().lower() == "auto":
        prepare_ahead: Any = "auto"
    elif raw_prepare_ahead is None:
        prepare_ahead = "auto"
    else:
        prepare_ahead = is_truthy_value(raw_prepare_ahead, default=True)
    min_prepare_turns = max(0, min(100, _parse_config_int(cfg.get("min_prepare_turns", 2), 2)))
    # hermes_defection.md H-2/H-8: a one-shot coding run has nobody to notice a 65K prompt. The
    # deterministic tool-result prune costs no LLM call; oneshot_prune_thresholds scales its
    # default trigger to large windows (32K/8K for small/unknown windows), explicit config wins.
    _prune_cfg = cfg.get("proactive_prune_tokens", cfg_get(DEFAULT_CONFIG, "compression", "proactive_prune_tokens"))
    _rearm_cfg = cfg.get(
        "proactive_prune_rearm_tokens",
        cfg_get(DEFAULT_CONFIG, "compression", "proactive_prune_rearm_tokens"))
    if agent_is_oneshot(agent) and (_prune_cfg in (None, 0) or _rearm_cfg in (None, 0)):
        # Large windows (>=200K) prune at half the window with trigger-sized runway so a long
        # one-shot run does not rewrite its cached prefix at 32K; small windows keep 32K / 8K.
        trigger, rearm = oneshot_prune_thresholds(_oneshot_prune_context_length(agent, context_length))
        if _prune_cfg in (None, 0):
            _prune_cfg = trigger
        if _rearm_cfg in (None, 0):
            _rearm_cfg = rearm
    min_prepare_growth_ratio = _clamped_config_float(
        cfg.get("min_prepare_growth_ratio", 0.15), 0.15, 0.0, 1.0)
    return CompressionSettings(
        threshold=threshold,
        autoraise_notice_enabled=autoraise_notice_enabled,
        enabled=_cfg_flag(cfg, "enabled", True),
        target_ratio=target_ratio,
        protect_last=protect_last,
        # "lean" keeps a clamped 2.5%/10K-25K verbatim tail (continuity rides the summary);
        # "legacy" restores the 0.20*threshold tail. Unknown → lean inside the compressor.
        tail_mode=str(cfg.get("tail_mode", "lean")).strip().lower(),
        # Actionable user messages guaranteed to survive in the tail (default 1, floor 1).
        min_tail_users=max(1, _parse_config_int(cfg.get("min_tail_user_messages", 1), 1)),
        max_attempts=min(max_attempts, 10),
        # Opt-in proactive tool-result prune trigger (0 = disabled; negatives = disabled).
        proactive_prune_tokens=max(0, _parse_config_int(_prune_cfg, 0)),
        proactive_prune_min_chars=_parse_config_int(
            cfg.get("proactive_prune_min_result_chars", 8000), 8000
        ),
        proactive_prune_min_reclaim=max(
            0, _parse_config_int(cfg.get("proactive_prune_min_reclaim_tokens", 4096), 4096)
        ),
        # Runway (tokens) the prompt must regrow before another prune may commit; 0 = trigger size.
        proactive_prune_rearm_tokens=max(0, _parse_config_int(_rearm_cfg, 0)),
        protect_first=protect_first,
        abort_on_summary_failure=_cfg_flag(cfg, "abort_on_summary_failure", False),
        # Per-model threshold overrides: keys substring-matched against the model name
        # (longest match wins); {} = global threshold for all models.
        model_thresholds={
            str(k): float(v) for k, v in _cfg_dict(cfg, "model_thresholds").items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        },
        threshold_tokens=threshold_tokens,
        checkpoint_required=checkpoint_required,
        # In-place compaction: no session-id rotation. default=True MUST match DEFAULT_CONFIG
        # (a False default flipped agents into rotation mode when the key was omitted).
        in_place=is_truthy_value(cfg.get("in_place"), default=True),
        # Opt-in: micro-compaction rewrites sent history per turn (breaks the cache prefix).
        micro_compact=is_truthy_value(cfg.get("micro_compact"), default=False),
        # Pass cadence in completed turns; each pass costs one prompt-cache break (>= 1).
        micro_compact_every_n_turns=max(
            1, _parse_config_int(cfg.get("micro_compact_every_n_turns", 1), 1)
        ),
        # Rolling-summary defrag threshold, in tokens.
        micro_compact_defrag_tokens=max(
            1, _parse_config_int(cfg.get("micro_compact_defrag_threshold_tokens", 2000), 2000)
        ),
        codex_app_server_auto=app_server_auto,
        codex_responses_native=responses_native,
        codex_responses_compact_threshold=compact_threshold,
        idle_compact_after_seconds=idle_compact_after_seconds,
        prepare_ahead=prepare_ahead,
        min_prepare_turns=min_prepare_turns,
        min_prepare_growth_ratio=min_prepare_growth_ratio,
        soft_threshold=soft_threshold,
        hard_threshold=hard_threshold,
        soft_threshold_no_retrieval=soft_no_retrieval,
        ledger_max_tokens=ledger_max_tokens,
        lean_user_messages_budget_chars=lean_user_budget,
        ledger_extraction=is_truthy_value(cfg.get("ledger_extraction"), default=True),
    )
