"""[CN-fork] P-107: log / tool-error noise found by the desktop self-audit."""

import json
import logging
from unittest.mock import patch

import pytest


def test_memory_missing_action_says_so():
    from tools.memory_tool import memory_tool, MemoryStore

    store = MemoryStore()
    out = json.loads(memory_tool(action=None, target="memory", content="x", store=store))
    assert out["success"] is False
    assert "Missing 'action'" in out["error"]
    assert "None" not in out["error"]


def test_memory_unknown_action_message_unchanged():
    from tools.memory_tool import memory_tool, MemoryStore

    out = json.loads(memory_tool(action="frobnicate", target="memory", content="x", store=MemoryStore()))
    assert "Unknown action 'frobnicate'" in out["error"]


def test_skill_manage_schema_states_create_description_limit():
    from tools.skill_manager_tool import SKILL_MANAGE_SCHEMA, SKILL_PROMPT_DESC_LIMIT

    content = SKILL_MANAGE_SCHEMA["parameters"]["properties"]["operations"]["items"]["properties"]["content"]
    assert f"<= {SKILL_PROMPT_DESC_LIMIT}" in content["description"]


def _caps_patches():
    class Caps:
        supports_vision = True
        supports_tools = True

    return (
        patch("agent.models_dev.get_model_capabilities", return_value=Caps()),
        patch("hermes_cli.model_normalize.detect_vendor", return_value="anthropic"),
    )


def test_first_party_fallback_listed_model_is_info_not_unlisted(caplog):
    # Real config: providers.custom:www-micuapi-ai.models.claude-opus-5-5 = {supports_tools: true}
    from agent import image_routing

    cfg = {"providers": {"custom:www-micuapi-ai": {"models": {"claude-opus-5-5": {"supports_tools": True}}}}}
    image_routing._first_party_fallback_warned.clear()
    a, b = _caps_patches()
    with a, b, caplog.at_level(logging.INFO, logger="agent.image_routing"):
        assert image_routing._first_party_capabilities("custom:www-micuapi-ai", "claude-opus-5-5", cfg) is not None
    recs = [r for r in caplog.records if "catalog entry" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    assert "not listed" not in recs[0].getMessage()
    assert "supports_vision" in recs[0].getMessage()


def test_first_party_fallback_unlisted_model_still_warns(caplog):
    from agent import image_routing

    image_routing._first_party_fallback_warned.clear()
    a, b = _caps_patches()
    with a, b, caplog.at_level(logging.INFO, logger="agent.image_routing"):
        image_routing._first_party_capabilities("micu", "claude-opus-5-5", {"providers": {"micu": {"models": {}}}})
    recs = [r for r in caplog.records if "catalog entry" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    assert "not listed" in recs[0].getMessage()


def test_copilot_degraded_warning_once_per_source(caplog, monkeypatch):
    from agent import credential_pool as cp

    monkeypatch.setattr(cp, "_COPILOT_DEGRADED_WARNED", set())
    import hermes_cli.auth as auth
    monkeypatch.setattr(auth, "is_source_suppressed", lambda *a, **k: False)
    monkeypatch.setattr(auth, "is_provider_explicitly_configured", lambda p: True)  # P-113 gate
    monkeypatch.setattr(cp, "_upsert_entry", lambda *a, **k: False, raising=False)
    import hermes_cli.copilot_auth as ca
    monkeypatch.setattr(ca, "resolve_copilot_token", lambda: ("ghu_raw", "gh auth token"), raising=False)
    monkeypatch.setattr(ca, "get_copilot_api_token", lambda t: (t, None), raising=False)
    with caplog.at_level(logging.WARNING, logger="agent.credential_pool"):
        for _ in range(3):
            cp._seed_from_singletons("copilot", [])
    hits = [r for r in caplog.records if "token exchange degraded" in r.getMessage()]
    assert len(hits) == 1
