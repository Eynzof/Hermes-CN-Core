"""Read-only 30-day half-life usage weights for the skills catalog ranking (P-077)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tools import skill_usage


def test_decayed_weights_halve_every_30_days_and_combine_use_and_view(monkeypatch):
    now = datetime(2026, 6, 1, tzinfo=UTC)
    usage = {
        "fresh": {"use_count": 1, "last_used_at": now.isoformat(), "view_count": 0},
        "month": {"use_count": 1, "last_used_at": (now - timedelta(days=30)).isoformat()},
        "viewed": {"use_count": 0, "view_count": 2, "last_viewed_at": now.isoformat()},
        "old": {"use_count": 10, "last_used_at": (now - timedelta(days=300)).isoformat()},
    }
    monkeypatch.setattr(skill_usage, "load_usage", lambda: usage)
    weights = skill_usage.decayed_usage_weights(
        ["fresh", "month", "viewed", "old", "missing"], half_life_days=30.0, now=now)
    assert weights["fresh"] == 1.0
    assert abs(weights["month"] - 0.5) < 1e-9
    assert weights["viewed"] == 2.0
    assert weights["old"] < 0.02
    assert weights["missing"] == 0.0


def test_never_used_and_naive_timestamps_are_handled(monkeypatch):
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    usage = {
        "naive": {"use_count": 1, "last_used_at": "2026-06-01T12:00:00"},
        "never": {"use_count": 0, "view_count": 0, "last_used_at": None},
    }
    monkeypatch.setattr(skill_usage, "load_usage", lambda: usage)
    weights = skill_usage.decayed_usage_weights(["naive", "never"], now=now)
    assert weights["naive"] == 1.0
    assert weights["never"] == 0.0
    assert skill_usage.decayed_usage_weights([]) == {}
