"""Parser for the ``compression`` config section and compressor prepare-ahead/rearm state.

Split out of ``agent/agent_init.py`` to keep it under the file-size ratchet.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # annotation only; runtime imports live inside functions (one-way import)
    from agent.agent_init import CompressionSettings


def _clamped_config_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def normalize_prepare_ahead_mode(raw: Any, *, default: bool | str = "auto") -> bool | str:
    """Normalize ``compression.prepare_ahead`` into ``"auto"`` | ``True`` | ``False``."""
    from utils import is_truthy_value

    if raw is None:
        return default
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm == "auto":
            return "auto"
        if norm in {"false", "0", "no", "off", "none", ""}:
            return False
        return True
    if isinstance(raw, bool):
        return raw
    return is_truthy_value(raw, default=(default is not False))


def init_compressor_prepare_state(
    compressor: Any,
    *,
    prepare_ahead: bool | str = False,
    min_prepare_turns: int = 2,
    min_prepare_growth_ratio: float = 0.15,
    proactive_prune_rearm_tokens: int = 0,
) -> None:
    """Install prepare-ahead auto-gate and proactive-prune rearm state on a ``ContextCompressor``."""
    mode = normalize_prepare_ahead_mode(prepare_ahead, default=False)
    compressor._prepare_ahead_mode = mode
    compressor._prepare_ahead = mode is not False
    compressor._min_prepare_turns = max(0, int(min_prepare_turns if min_prepare_turns is not None else 2))
    compressor._min_prepare_growth_ratio = max(
        0.0, min(1.0, float(min_prepare_growth_ratio if min_prepare_growth_ratio is not None else 0.15)),
    )
    compressor.proactive_prune_rearm_tokens = max(0, int(proactive_prune_rearm_tokens or 0))
    compressor._last_compaction_prompt_tokens = 0
    compressor._assistant_turns_since_compaction = 0


def _parse_compression_config(agent, _agent_cfg) -> CompressionSettings:
    """Parse the ``compression`` section. Defaults here MUST match DEFAULT_CONFIG."""
    from agent.agent_init import (
        DEFAULT_CONFIG, CompressionSettings, _cfg_dict, _cfg_flag, _codex_app_server_auto,
        _compression_threshold, _parse_config_int, _positive_int, cfg_get, is_truthy_value,
        native_compaction_settings,
    )
    import agent.oneshot_footprint as _oneshot

    cfg = _cfg_dict(_agent_cfg, "compression")
    threshold, autoraise_notice_enabled = _compression_threshold(agent, cfg)
    # Plain int()/float() coercions raise on garbage; evaluated up front, in config order.
    target_ratio = float(cfg.get("target_ratio", 0.20))
    protect_last = int(cfg.get("protect_last_n", 20))
    max_attempts = _parse_config_int(cfg.get("max_attempts", 3), 3)
    if max_attempts < 1:
        max_attempts = 3
    threshold_tokens = cfg.get("threshold_tokens", cfg_get(DEFAULT_CONFIG, "compression", "threshold_tokens"))
    if threshold_tokens is not None:
        threshold_tokens = _positive_int(threshold_tokens)
    protect_first = max(0, int(cfg.get("protect_first_n", 3)))
    checkpoint_required = is_truthy_value(cfg.get("checkpoint_required"), default=False)
    from agent.conversation_compression_checkpoint import _refuse_checkpoint_required_on_codex_app_server
    _refuse_checkpoint_required_on_codex_app_server(checkpoint_required, getattr(agent, "api_mode", None))
    responses_native, compact_threshold = native_compaction_settings(cfg)
    idle_compact_after_seconds = max(0, int(cfg.get("idle_compact_after_seconds", 0)))

    raw_rearm = cfg.get(
        "proactive_prune_rearm_tokens",
        cfg_get(DEFAULT_CONFIG, "compression", "proactive_prune_rearm_tokens"),
    )
    if raw_rearm in (None, 0) and _oneshot.agent_is_oneshot(agent):
        oneshot_rearm = getattr(_oneshot, "ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS", 0)
        if oneshot_rearm:
            raw_rearm = oneshot_rearm

    prepare_ahead = normalize_prepare_ahead_mode(cfg.get("prepare_ahead", "auto"), default="auto")
    min_prepare_turns = max(0, min(100, _parse_config_int(cfg.get("min_prepare_turns", 2), 2)))
    min_prepare_growth_ratio = _clamped_config_float(cfg.get("min_prepare_growth_ratio", 0.15), 0.15, 0.0, 1.0)

    return CompressionSettings(
        threshold=threshold,
        autoraise_notice_enabled=autoraise_notice_enabled,
        enabled=_cfg_flag(cfg, "enabled", True),
        target_ratio=target_ratio,
        protect_last=protect_last,
        tail_mode=str(cfg.get("tail_mode", "lean")).strip().lower(),
        min_tail_users=max(1, _parse_config_int(cfg.get("min_tail_user_messages", 1), 1)),
        max_attempts=min(max_attempts, 10),
        proactive_prune_tokens=max(0, _parse_config_int(cfg.get("proactive_prune_tokens", 0), 0)),
        proactive_prune_min_chars=_parse_config_int(
            cfg.get("proactive_prune_min_result_chars", 8000), 8000
        ),
        proactive_prune_min_reclaim=max(
            0, _parse_config_int(cfg.get("proactive_prune_min_reclaim_tokens", 4096), 4096)
        ),
        proactive_prune_rearm_tokens=max(0, _parse_config_int(raw_rearm, 0)),
        protect_first=protect_first,
        abort_on_summary_failure=_cfg_flag(cfg, "abort_on_summary_failure", False),
        model_thresholds={
            str(k): float(v) for k, v in _cfg_dict(cfg, "model_thresholds").items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        },
        threshold_tokens=threshold_tokens,
        checkpoint_required=checkpoint_required,
        in_place=is_truthy_value(cfg.get("in_place"), default=True),
        micro_compact=is_truthy_value(cfg.get("micro_compact"), default=False),
        micro_compact_every_n_turns=max(
            1, _parse_config_int(cfg.get("micro_compact_every_n_turns", 1), 1)
        ),
        micro_compact_defrag_tokens=max(
            1, _parse_config_int(cfg.get("micro_compact_defrag_threshold_tokens", 2000), 2000)
        ),
        codex_app_server_auto=_codex_app_server_auto(cfg),
        codex_responses_native=responses_native,
        codex_responses_compact_threshold=compact_threshold,
        idle_compact_after_seconds=idle_compact_after_seconds,
        prepare_ahead=prepare_ahead,
        min_prepare_turns=min_prepare_turns,
        min_prepare_growth_ratio=min_prepare_growth_ratio,
        ledger_extraction=is_truthy_value(cfg.get("ledger_extraction"), default=True),
        ledger_max_tokens=max(50, min(4000, _parse_config_int(cfg.get("ledger_max_tokens", 500), 500))),
    )
