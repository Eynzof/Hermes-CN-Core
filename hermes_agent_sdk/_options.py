"""Config-derived defaults for a new SDK session (same profile config as the CLI)."""

from __future__ import annotations

from typing import Any

DEFAULT_PLATFORM = "sdk"
# A script session mirrors an interactive CLI session, so ``platform_toolsets.cli`` is the default
# toolset list (the user configures it with ``hermes tools``); ``Session(enabled_toolsets=...)``
# overrides it per session.
_TOOLSET_PLATFORM = "cli"


def resolve_config_defaults() -> dict[str, Any]:
    """Read model/provider/toolsets/turn limits from the active profile's ``config.yaml``."""
    from hermes_cli.config import load_config_readonly, resolve_turn_limit, split_model_config_default
    from hermes_cli.tools_config import _get_platform_tools

    cfg = load_config_readonly()
    model_cfg = cfg.get("model")
    if isinstance(model_cfg, dict):
        default_raw = model_cfg.get("default") or model_cfg.get("model") or ""
        cfg_provider = model_cfg.get("provider") or ""
    else:
        default_raw = model_cfg or ""
        cfg_provider = ""
    model, nested_provider = split_model_config_default(default_raw)
    agent_cfg = cfg.get("agent")
    if not isinstance(agent_cfg, dict):
        agent_cfg = {}
    run_budget = agent_cfg.get("run_budget_seconds")
    return {
        "model": model,
        "provider": nested_provider or cfg_provider or "auto",
        "enabled_toolsets": sorted(_get_platform_tools(cfg, _TOOLSET_PLATFORM)),
        "max_iterations": resolve_turn_limit(agent_cfg.get("max_turns")),
        "run_budget_seconds": float(run_budget) if isinstance(run_budget, (int, float)) else None,
    }
