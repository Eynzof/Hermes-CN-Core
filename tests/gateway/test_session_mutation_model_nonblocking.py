"""Behavior contracts for non-blocking selection guards in gateway/session_mutation_model.py (P-211 / P-028)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.models_dev import ModelInfo
from agent.usage_anchor import capture_usage_anchor
from gateway.session_mutation_model import _selection_guard_refusal
from hermes_cli import model_selection_guards
from hermes_cli.model_switch import ModelSwitchResult
from persistence.workers.vocabulary import USAGE_ANCHOR_MODEL_CONFIG_KEY
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session


def _make_authority(handle, *, resident_agent=None):
    runner = SimpleNamespace(_resident_agent_for=lambda _route: resident_agent)
    return SimpleNamespace(runner=runner, persistence=handle)


@pytest.mark.asyncio
async def test_selection_guard_refusal_passes_allow_network_false_and_skips_live_pricing(tmp_path, monkeypatch):
    """_selection_guard_refusal must pass allow_network=False so cold/unknown pricing never blocks on HTTP."""
    seen_allow_network: list[bool] = []
    pricing_probes: list[tuple[tuple, dict]] = []
    models_dev_fetches: list[tuple[tuple, dict]] = []
    real_selection_warnings = model_selection_guards.selection_warnings

    def _spy_selection_warnings(*args, **kwargs):
        seen_allow_network.append(kwargs.get("allow_network", True))
        return real_selection_warnings(*args, **kwargs)

    def _record_pricing_probe(*args, **kwargs):
        pricing_probes.append((args, kwargs))

    def _record_models_dev_http(*args, **kwargs):
        models_dev_fetches.append((args, kwargs))
        raise RuntimeError("offline")

    monkeypatch.setattr(model_selection_guards, "selection_warnings", _spy_selection_warnings)
    monkeypatch.setattr("agent.usage_pricing.get_pricing_entry", _record_pricing_probe)
    monkeypatch.setattr("agent.models_dev.requests.get", _record_models_dev_http)

    with open_persistence(profile_scope(home=tmp_path)) as handle:
        authority = _make_authority(handle)
        live = SimpleNamespace(route="route-1")
        current = SimpleNamespace(model="deepseek-chat", provider="deepseek", base_url="", api_key="")
        snapshot = {"target": "sid-1", "target_revision": 1, "receipt": {"session_id": "sid-1"}}
        result = ModelSwitchResult(
            success=True,
            new_model="unpriced/custom-model",
            target_provider="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-test",
            model_info=None,
        )

        refusal = await _selection_guard_refusal(authority, live, {}, snapshot, current, result)

    assert refusal is None
    assert seen_allow_network == [False]
    assert pricing_probes == []
    assert models_dev_fetches == []


@pytest.mark.asyncio
async def test_selection_guard_refusal_still_enforces_expensive_and_large_context_guards_offline(
    tmp_path, monkeypatch
):
    """With allow_network=False, expensive-model and large-context guards still return confirmation_required."""
    seen_allow_network: list[bool] = []
    pricing_probes: list[tuple[tuple, dict]] = []
    real_selection_warnings = model_selection_guards.selection_warnings

    def _spy_selection_warnings(*args, **kwargs):
        seen_allow_network.append(kwargs.get("allow_network", True))
        return real_selection_warnings(*args, **kwargs)

    monkeypatch.setattr(model_selection_guards, "selection_warnings", _spy_selection_warnings)
    monkeypatch.setattr(model_selection_guards, "_context_cache_threshold", lambda: 1000)
    monkeypatch.setattr("agent.usage_pricing.get_pricing_entry", lambda *a, **k: pricing_probes.append((a, k)))

    with open_persistence(profile_scope(home=tmp_path)) as handle:
        sid = seed_session(handle, "sid-guarded", "cli", model="deepseek-chat")
        seed_messages(handle, sid, {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"})
        messages = conversation(handle, sid)
        handle.sessions.patch_model_config(
            sid,
            {USAGE_ANCHOR_MODEL_CONFIG_KEY: capture_usage_anchor(250_000, 10, messages)},
        )

        authority = _make_authority(handle)
        live = SimpleNamespace(route="route-guarded")
        current = SimpleNamespace(model="deepseek-chat", provider="deepseek", base_url="", api_key="")
        snapshot = {"target": sid, "target_revision": 2, "receipt": {"session_id": sid}}

        expensive_info = ModelInfo(
            id="expensive/flagship",
            name="expensive/flagship",
            family="flagship",
            provider_id="openrouter",
            cost_input=50.0,
            cost_output=200.0,
        )
        result = ModelSwitchResult(
            success=True,
            new_model="expensive/flagship",
            target_provider="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-test",
            model_info=expensive_info,
        )

        refusal = await _selection_guard_refusal(authority, live, {}, snapshot, current, result)

    assert seen_allow_network == [False]
    assert pricing_probes == []
    assert refusal is not None
    assert refusal["status"] == "confirmation_required"
    assert refusal["confirm_required"] is True
    kinds = {w["kind"] for w in refusal["warnings"]}
    assert {"cost", "context_cache"} <= kinds
    details = {w["kind"]: w["details"] for w in refusal["warnings"]}
    assert details["cost"]["input_cost_per_million"] == "50.00"
    assert details["cost"]["output_cost_per_million"] == "200.00"
    assert details["context_cache"] == {"context_tokens": 250_010, "threshold": 1000}
    assert refusal["confirm_message"] == "\n\n".join(w["message"] for w in refusal["warnings"])
    assert "LARGE CONTEXT" in refusal["confirm_message"]
