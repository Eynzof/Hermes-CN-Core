"""Behavior contracts for <available_skills> token budgeting, decayed usage ranking,
description-change delta notes, and 1.0 context_inventory / bundled_skills_switch compatibility (P-170)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_decayed_usage_weights_applies_30_day_half_life(monkeypatch, tmp_path):
    from tools.skill_usage import decayed_usage_weights, save_usage

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    save_usage({
        "fresh": {
            "use_count": 4,
            "last_used_at": now.isoformat(),
            "view_count": 0,
            "last_viewed_at": None,
        },
        "thirty_days_old": {
            "use_count": 4,
            "last_used_at": (now - timedelta(days=30)).isoformat(),
            "view_count": 0,
            "last_viewed_at": None,
        },
    })
    weights = decayed_usage_weights(["fresh", "thirty_days_old", "never_used"], now=now)
    assert weights["fresh"] == pytest.approx(4.0, rel=1e-4)
    assert weights["thirty_days_old"] == pytest.approx(2.0, rel=1e-4)
    assert weights["never_used"] == 0.0


def test_render_skills_index_budgets_and_prioritizes_pinned_and_high_usage():
    from agent.skills_index_budget import render_skills_index, usage_tier

    assert usage_tier(0.0) == 0
    assert usage_tier(1.0) == 1
    assert usage_tier(100.0) == 4

    skills = {
        "dev": [
            ("alpha-cold", "Cold skill desc " + "x" * 180, "Cold skill desc " + "x" * 180),
            ("beta-hot", "Hot skill desc " + "y" * 180, "Hot skill desc " + "y" * 180),
            ("hermes-agent", "Use and configure Hermes Agent.", "Use and configure Hermes Agent."),
            ("zeta-cold", "Another cold skill " + "z" * 180, "Another cold skill " + "z" * 180),
        ]
    }
    rendered = render_skills_index(
        skills,
        pinned_names=("hermes-agent",),
        weights={"beta-hot": 10.0, "alpha-cold": 0.0, "zeta-cold": 0.0},
        budget_tokens=120,
        desc_max_chars=256,
    )
    # Pinned hermes-agent and high-usage beta-hot keep full descriptions; cold skills overflow to [names only].
    assert "- hermes-agent: Use and configure Hermes Agent." in rendered
    assert "- beta-hot: Hot skill desc" in rendered
    assert "[names only]:" in rendered
    assert "alpha-cold" in rendered
    assert "zeta-cold" in rendered
    # Preserves 1.0 context_inventory framing.
    assert rendered.startswith("## Skills\nBefore replying, scan the skills below.")
    assert rendered.endswith("Only proceed without loading a skill if genuinely none are relevant to the task.")


def test_render_skills_index_budget_zero_restores_legacy_alphabetical():
    from agent.skills_index_budget import render_skills_index

    skills = {
        "dev": [
            ("zeta", "Zeta short.", "Zeta very long description that should not appear in legacy."),
            ("alpha", "Alpha short.", "Alpha very long description."),
        ]
    }
    rendered = render_skills_index(skills, budget_tokens=0)
    assert "    - alpha: Alpha short." in rendered
    assert "    - zeta: Zeta short." in rendered
    assert "very long description" not in rendered


def test_skills_index_delta_detects_description_changes(monkeypatch):
    from agent.skills_index_delta import stage_skills_index_note

    old_prompt = "<available_skills>\n  - my-skill: Old summary.\n</available_skills>"
    new_prompt = "<available_skills>\n  - my-skill: New improved summary.\n</available_skills>"
    monkeypatch.setattr("agent.system_prompt._skills_prompt", lambda _agent: new_prompt)

    agent = SimpleNamespace(session_id="sess-delta", provider="openai", api_mode="chat_completions")
    assert stage_skills_index_note(agent, old_prompt, []) is True
    note = agent._skills_index_note
    assert "Descriptions updated" in note
    assert "New improved summary." in note
    # Second turn with same state does not re-stage.
    assert stage_skills_index_note(agent, old_prompt, []) is False


def test_context_inventory_parses_budgeted_partial_names_only_rows():
    from agent.context_inventory import stored_context_inventory
    from agent.skills_index_budget import render_skills_index

    skills = {
        "dev": [
            ("alpha", "Alpha desc " + "a" * 160, "Alpha desc " + "a" * 160),
            ("beta", "Beta desc " + "b" * 160, "Beta desc " + "b" * 160),
            ("gamma", "Gamma desc " + "c" * 160, "Gamma desc " + "c" * 160),
        ]
    }
    prompt = render_skills_index(skills, pinned_names=("alpha",), budget_tokens=80, desc_max_chars=256)
    assert "    [names only]:" in prompt

    inv = stored_context_inventory(prompt, [], [])
    skills_group = next(g for g in inv["groups"] if g["id"] == "skills")
    skill_items = {it["name"]: it for it in skills_group["items"] if it["kind"] == "skill"}
    assert set(skill_items) == {"alpha", "beta", "gamma"}
    assert skill_items["beta"]["category"] == "dev"
    assert skill_items["gamma"]["category"] == "dev"
