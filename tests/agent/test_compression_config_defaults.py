"""A failed config load hands ``_parse_compression_config`` ``{}``; every key must fall back to
DEFAULT_CONFIG, and an explicit ``threshold_tokens: null`` must stay the ratio-only opt-out."""

from types import SimpleNamespace

import pytest

from agent.agent_init import _parse_compression_config
from hermes_cli.config import DEFAULT_CONFIG


def _agent():
    return SimpleNamespace(model="m", provider="openrouter", api_mode="chat_completions", quiet_mode=True)


@pytest.mark.parametrize(
    ("agent_cfg", "expected"),
    [
        ({}, DEFAULT_CONFIG["compression"]["threshold_tokens"]),  # config-load failure → shipped default
        ({"compression": {"threshold_tokens": None}}, None),  # explicit null → ratio-only opt-out
    ],
)
def test_threshold_tokens_default_and_null_opt_out(agent_cfg, expected):
    cs = _parse_compression_config(_agent(), agent_cfg)
    assert cs.threshold_tokens == expected
    assert cs.threshold == DEFAULT_CONFIG["compression"]["threshold"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("auto", "auto"),
        ("AUTO", "auto"),
        (None, "auto"),
        (True, True),
        ("yes", True),
        (False, False),
        ("false", False),
    ],
)
def test_compression_config_prepare_ahead_mode(raw, expected):
    """``prepare_ahead`` is tri-state: "auto" (growth + turn gate), bool, or absent → auto."""
    cs = _parse_compression_config(_agent(), {"compression": {"prepare_ahead": raw}})
    assert cs.prepare_ahead == expected


def test_compression_config_prepare_ahead_auto_gate_defaults_and_clamps():
    cs = _parse_compression_config(_agent(), {})
    assert cs.min_prepare_turns == 2
    assert cs.min_prepare_growth_ratio == 0.15
    clamped = _parse_compression_config(
        _agent(), {"compression": {"min_prepare_turns": 5000, "min_prepare_growth_ratio": 5.0}})
    assert clamped.min_prepare_turns == 100
    assert clamped.min_prepare_growth_ratio == 1.0
