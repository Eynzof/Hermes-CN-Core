"""compression.proactive_prune_* — config parse seam for the proactive prune.

Mirrors ``test_compression_max_attempts_config.py``: the three knobs are
parsed in ``agent_init`` with the same hardened semantics (booleans rejected,
fractional floats rejected — not truncated, integral floats and numeric
strings accepted) and attached to the built-in compressor.  Default is
0 / 8000 / 4096, i.e. the feature is OFF and behavior-neutral unless
``proactive_prune_tokens`` is set above 0.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

from hermes_state import SessionDB
from run_agent import AIAgent


def _config(**prune_keys) -> dict:
    compression = {
        "enabled": True,
        "threshold": 0.50,
        "target_ratio": 0.20,
        "protect_first_n": 3,
        "protect_last_n": 20,
    }
    compression.update(prune_keys)
    return {
        "compression": compression,
        "prompt_caching": {"cache_ttl": "5m"},
        "sessions": {},
        "bedrock": {},
    }


def _make_agent(monkeypatch, tmp_path: Path, **prune_keys):
    from hermes_cli import config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda: _config(**prune_keys))

    monkeypatch.setattr(config_mod, "load_config_readonly", lambda: _config(**prune_keys))
    db = SessionDB(db_path=tmp_path / "state.db")
    with contextlib.redirect_stdout(io.StringIO()):
        agent = AIAgent(
            base_url="https://chatgpt.com/backend-api/codex",
            api_key="test-key",
            provider="openai-codex",
            model="gpt-5.5",
            enabled_toolsets=[],
            disabled_toolsets=[],
            quiet_mode=True,
            skip_memory=True,
            session_db=db,
            session_id="proactive-prune-config-test",
        )
    return agent


class TestProactivePruneConfig:

    def test_custom_values_are_honored(self, monkeypatch, tmp_path):
        agent = _make_agent(
            monkeypatch,
            tmp_path,
            proactive_prune_tokens=48_000,
            proactive_prune_min_result_chars=12_000,
            proactive_prune_min_reclaim_tokens=8_192,
        )
        cc = agent.context_compressor
        assert cc.proactive_prune_tokens == 48_000
        assert cc.proactive_prune_min_result_chars == 12_000
        assert cc.proactive_prune_min_reclaim_tokens == 8_192

    def test_boolean_is_rejected_not_coerced(self, monkeypatch, tmp_path):
        # bool subclasses int: YAML `proactive_prune_tokens: true` must fall
        # back to disabled, never coerce to 1 token.
        agent = _make_agent(monkeypatch, tmp_path, proactive_prune_tokens=True)
        assert agent.context_compressor.proactive_prune_tokens == 0





    def test_oneshot_session_arms_the_prune_unless_config_sets_its_own_trigger(self, monkeypatch, tmp_path):
        """hermes_defection.md H-2/H-8: a one-shot run has nobody to interrupt a 65K prompt, so it
        arms the deterministic prune by default (no summarizer call); an explicit trigger wins, and
        an interactive session keeps the 0 (off) default."""
        from agent.oneshot_footprint import ONESHOT_PROACTIVE_PRUNE_TOKENS

        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
        one = _make_agent(monkeypatch, tmp_path)
        assert one.context_compressor.proactive_prune_tokens == ONESHOT_PROACTIVE_PRUNE_TOKENS

        explicit = _make_agent(monkeypatch, tmp_path, proactive_prune_tokens=64_000)
        assert explicit.context_compressor.proactive_prune_tokens == 64_000

        monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
        interactive = _make_agent(monkeypatch, tmp_path)
        assert interactive.context_compressor.proactive_prune_tokens == 0

    def test_oneshot_session_arms_the_rearm_runway_and_interactive_keeps_the_trigger_size(
            self, monkeypatch, tmp_path):
        """hermes_defection.md 2026-12-24 defect 4: a one-shot session re-arms at 8K (T30's last
        re-arm was 55,614 tokens); an interactive session keeps 0 = trigger size, and an explicit
        config value wins in both."""
        from agent.oneshot_footprint import ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS

        assert ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS == 8_000
        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
        one = _make_agent(monkeypatch, tmp_path)
        assert one.context_compressor.proactive_prune_tokens >= ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS
        assert one.context_compressor.proactive_prune_rearm_tokens == ONESHOT_PROACTIVE_PRUNE_REARM_TOKENS

        explicit = _make_agent(monkeypatch, tmp_path, proactive_prune_rearm_tokens=16_000)
        assert explicit.context_compressor.proactive_prune_rearm_tokens == 16_000

        monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
        interactive = _make_agent(monkeypatch, tmp_path)
        assert interactive.context_compressor.proactive_prune_rearm_tokens == 0
        from hermes_cli.config_defaults import DEFAULT_CONFIG
        assert DEFAULT_CONFIG["compression"]["proactive_prune_rearm_tokens"] == 0
