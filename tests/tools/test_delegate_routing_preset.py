"""Two-regime delegation routing preset and the M6 delegation knobs (Stage 3 / M6a)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tools import delegate_tool_config as dtc


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    state: dict = {}
    monkeypatch.setattr(dtc, "_cfg", lambda: state)
    return state


def _parent():
    return SimpleNamespace(request_overrides=None, model="parent-model")


def test_inherit_preset_is_the_default_and_leaves_the_child_on_the_parent_model(_cfg):
    _cfg.update({"routing_preset": "inherit", "worker_model": "flash-model", "worker_provider": ""})
    assert dtc._get_routing_preset() == "inherit"
    creds = dtc._resolve_delegation_credentials(dict(_cfg), _parent())
    assert creds["model"] is None and creds["provider"] is None


def test_asymmetric_flash_preset_gives_children_the_worker_model_only(_cfg):
    _cfg.update({"routing_preset": "asymmetric_flash", "worker_model": "flash-model"})
    creds = dtc._resolve_delegation_credentials(dict(_cfg), _parent())
    # Worker model is the child default; the provider stays inherited (None) unless worker_provider is set.
    assert creds["model"] == "flash-model"
    assert creds["provider"] is None


def test_explicit_delegation_model_wins_over_the_preset(_cfg):
    _cfg.update({"routing_preset": "asymmetric_flash", "worker_model": "flash-model", "model": "explicit-model"})
    creds = dtc._resolve_delegation_credentials(dict(_cfg), _parent())
    assert creds["model"] == "explicit-model"


def test_worker_provider_resolves_through_the_runtime_provider_path(_cfg, monkeypatch):
    _cfg.update({"routing_preset": "asymmetric_flash", "worker_model": "flash-model", "worker_provider": "openrouter"})
    seen = {}

    def fake_runtime(v, explicit_request_overrides, explicit_base_url=None):
        seen["model"] = v["model"]
        seen["provider"] = v["provider"]
        return {"model": v["model"], "provider": v["provider"], "base_url": "https://router.example/v1",
                "api_key": "sk-test", "api_mode": None, "request_overrides": explicit_request_overrides}

    monkeypatch.setattr(dtc, "_runtime_provider_credentials", fake_runtime)
    creds = dtc._resolve_delegation_credentials(dict(_cfg), _parent())
    assert seen == {"model": "flash-model", "provider": "openrouter"}
    assert creds["provider"] == "openrouter" and creds["model"] == "flash-model"


def test_routing_preset_overrides_are_cfg_only(_cfg):
    # The helper takes the cfg mapping it is given (a per-call cfg wins over the section read).
    assert dtc._routing_preset_overrides({"routing_preset": "asymmetric_flash", "worker_model": "w"}) == {"model": "w"}
    assert dtc._routing_preset_overrides({"routing_preset": "inherit", "worker_model": "w"}) == {}
    assert dtc._routing_preset_overrides({}) == {}


def test_unknown_preset_falls_back_to_inherit(_cfg):
    _cfg.update({"routing_preset": "turbo"})
    assert dtc._get_routing_preset() == "inherit"


def test_delegation_queue_and_report_knobs_defaults_and_clamping(_cfg):
    # Empty config: documented defaults.
    assert dtc._get_max_queued_children() == 20
    assert dtc._get_release_slot_on_human_wait() is True
    assert dtc._get_max_pending_human_escalations() == 5
    assert dtc._get_coordinator_max_summary_tokens() == 4000
    assert dtc._get_report_batch_window_seconds() == 60.0
    assert dtc._get_report_head_tail_ratio() == 0.5

    # Garbage never breaks the agent: clamped or defaulted.
    _cfg.update({"max_queued_children": "nope", "max_pending_human_escalations": 0,
                 "report_batch_window_seconds": "x", "report_head_tail_ratio": 99,
                 "release_slot_on_human_wait": "false"})
    assert dtc._get_max_queued_children() == 20
    assert dtc._get_max_pending_human_escalations() == 1
    assert dtc._get_report_batch_window_seconds() == 60.0
    assert dtc._get_report_head_tail_ratio() == 0.9
    assert dtc._get_release_slot_on_human_wait() is False

    _cfg.update({"max_queued_children": -3, "coordinator_max_summary_tokens": 0, "report_head_tail_ratio": 0.01})
    assert dtc._get_max_queued_children() == 0  # 0 disables the queue (legacy reject/sync fallback)
    assert dtc._get_coordinator_max_summary_tokens() == 0  # 0 disables the coordinator ceiling
    assert dtc._get_report_head_tail_ratio() == 0.1
