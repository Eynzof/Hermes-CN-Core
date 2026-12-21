"""Budgeted, usage-ranked <available_skills> renderer (P-077)."""
from __future__ import annotations

import math

from agent import prompt_builder as pb
from agent.skills_index_budget import (
    CatalogConfig, build_budget, estimate_tokens, load_budget_config, pinned_skill_names,
    render_skills_index, usage_tier,
)
from agent.skills_index_delta import index_entries


def _block(text: str) -> str:
    start = text.index("<available_skills>") + len("<available_skills>")
    end = text.index("</available_skills>")
    return text[start:end].strip("\n")


def _block_tokens(text: str) -> int:
    return estimate_tokens(_block(text))


def _write_skill(skills, name, description, *, category="devops"):
    path = skills / category / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\nBody.\n", encoding="utf-8")


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(pb, "get_disabled_skill_names", lambda *_: set())
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    return tmp_path / "skills"


def test_config_defaults_and_budget_math():
    cfg = load_budget_config({})
    assert cfg.budget_pct == 2.0 and cfg.max_tokens == 5000 and cfg.desc_max_chars == 1024
    assert cfg.enabled is True
    assert build_budget(100_000, cfg) == 2000
    assert build_budget(1_000_000, cfg) == 5000
    assert build_budget(0, cfg) == 5000  # unknown context uses the absolute cap

    disabled = load_budget_config({"catalog_max_tokens": 0})
    assert disabled.enabled is False and build_budget(100_000, disabled) == 0
    disabled_pct = load_budget_config({"catalog_budget_pct": 0})
    assert disabled_pct.enabled is False and build_budget(100_000, disabled_pct) == 0

    clamped = load_budget_config({"catalog_budget_pct": 99, "catalog_max_tokens": 999_999,
                                  "catalog_desc_max_chars": 99999})
    assert clamped.budget_pct == 20.0 and clamped.max_tokens == 20000 and clamped.desc_max_chars == 2048
    clamped_low = load_budget_config({"catalog_budget_pct": -1, "catalog_max_tokens": 1,
                                      "catalog_desc_max_chars": 1})
    assert clamped_low.budget_pct == 0.0 and clamped_low.max_tokens == 200 and clamped_low.desc_max_chars == 60
    assert pinned_skill_names({"auto_load": ["alpha", " hermes-agent "]}) == frozenset(
        {"hermes-agent", "alpha"})


def test_full_descriptions_are_not_clipped_at_60_chars_when_budget_allows():
    long_desc = "A" * 300
    cats = {"devops": [("alpha", "A" * 57 + "...", long_desc)]}
    out = render_skills_index(cats, budget_tokens=10_000, desc_max_chars=1024)
    assert long_desc in out
    assert index_entries(out).keys() == {"alpha"}


def test_pinned_and_highest_usage_tier_keep_descriptions_others_collapse():
    cats = {"cat": [
        ("aaa", "short", "A" * 600),
        ("bbb", "short", "B" * 600),
        ("hermes-agent", "short", "H" * 600),
        ("hot", "short", "T" * 600),
        ("zzz", "short", "Z" * 600),
    ]}
    weights = {"hot": 100.0}
    out = render_skills_index(
        cats, pinned_names={"hermes-agent"}, weights=weights, budget_tokens=400, desc_max_chars=1024)
    entries = index_entries(out)
    assert set(entries) == {"aaa", "bbb", "hermes-agent", "hot", "zzz"}
    assert entries["hermes-agent"]  # pinned keeps its description regardless of budget
    assert "H" * 100 in out
    assert entries["hot"] and "T" * 100 in out
    assert entries["aaa"] == "" and entries["bbb"] == "" and entries["zzz"] == ""
    assert "[names only]:" in out
    assert "A" * 100 not in out


def test_budget_zero_reproduces_legacy_alphabetical_render(tmp_path, monkeypatch):
    skills = _home(tmp_path, monkeypatch)
    _write_skill(skills, "zeta", "Zeta skill.", category="devops")
    _write_skill(skills, "alpha", "Alpha skill.", category="devops")
    _write_skill(skills, "solo", "Solo skill.", category="solo")

    from agent import skills_index_budget as budget
    monkeypatch.setattr(budget, "load_budget_config", lambda *_a, **_k: CatalogConfig(2.0, 0, 1024, False))
    legacy = pb.build_skills_system_prompt(available_tools={"skill_view", "skills_list"})

    assert "  devops:\n    - alpha: Alpha skill.\n    - zeta: Zeta skill." in legacy
    assert "  - solo: Solo skill." in legacy
    assert "[names only]" not in legacy
    # order is alphabetical by category, then skill name
    assert legacy.index("  devops:") < legacy.index("  - solo:")


def test_usage_tier_ranks_higher_usage_first_and_is_deterministic():
    desc_a = "A" * 120
    desc_z = "Z" * 120
    cats = {"cat": [("aaa", "s", desc_a), ("zzz", "s", desc_z)]}
    # Enough for one description (~40 tokens) but not both (~66 tokens).
    budget = 50
    hot = render_skills_index(cats, weights={"zzz": 100.0}, budget_tokens=budget, desc_max_chars=1024)
    assert "Z" * 100 in hot and "A" * 100 not in hot
    cold = render_skills_index(cats, weights={"zzz": 0.0, "aaa": 0.0},
                               budget_tokens=budget, desc_max_chars=1024)
    assert "A" * 100 in cold and "Z" * 100 not in cold  # equal tiers fall back to alphabetical
    again = render_skills_index(cats, weights={"zzz": 100.0}, budget_tokens=budget, desc_max_chars=1024)
    assert hot == again
    assert usage_tier(0.0) == 0 and usage_tier(1.0) == 1 and usage_tier(100.0) == 4


def test_description_clipping_respects_desc_max_chars_at_word_boundary():
    desc = " ".join(["word"] * 500)  # 2499 chars
    cats = {"devops": [("long", "short", desc)]}
    out = render_skills_index(cats, budget_tokens=10_000, desc_max_chars=200)
    entry = index_entries(out)["long"]
    assert entry.endswith("...")
    assert len(entry) <= 200 + len("- long: ")


def test_scale_25_200_and_2000_skills_keep_names_and_budget():
    for count in (25, 200, 2000):
        cats: dict[str, list[tuple[str, str, str]]] = {}
        for i in range(count):
            name = f"s{i:04d}"
            category = f"cat{i % 10:02d}"
            cats.setdefault(category, []).append((name, "short", f"{name} description " * 6))
        out = render_skills_index(cats, budget_tokens=5000, desc_max_chars=1024)
        with_block = out
        assert len(index_entries(with_block)) == count
        assert _block_tokens(with_block) <= 5000
        if count > 25:
            assert "[names only]:" in out  # the rest collapsed, names still listed
