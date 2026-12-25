"""Behaviour contracts for GET /api/analytics/usage (Eynzof/Hermes-CN-Desktop#827).

Verifies that the dashboard usage analytics endpoint returns the full desktop
contract: ``top_sessions`` ordered by token volume with bounded size,
``cache_write_tokens`` across daily/model/totals/comparison, ``provider`` and
cache/reasoning counters on ``by_model`` (including auxiliary usage), non-null
zero totals on empty windows, and disjoint previous-window comparison totals.
"""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.web_routers import analytics
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def analytics_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    app = FastAPI()
    app.include_router(analytics.router)
    client = TestClient(app)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.ready()
        yield store, client


def _seed_usage_session(
    store,
    session_id: str,
    *,
    started_at: float,
    ended_at: float | None = None,
    title: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    api_calls: int = 0,
    estimated_cost: float | None = None,
) -> None:
    seed_session(store, session_id, "cli", model=model)
    if any((input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, api_calls)):
        store.usage.queue_usage(
            session_id,
            UsageDelta(
                tokens=TokenCounts(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read_tokens,
                    cache_write_tokens=cache_write_tokens,
                    reasoning_tokens=reasoning_tokens,
                ),
                api_call_count=api_calls,
                estimated_cost_usd=estimated_cost,
                route=BillingRoute(model=model, billing_provider=provider) if model or provider else None,
            ),
        )
        assert store.usage.flush_usage()
    raw_holder(store)._execute_write(
        lambda conn: conn.execute(
            "UPDATE sessions SET started_at = ?, ended_at = ?, title = ?, billing_provider = ? WHERE id = ?",
            (started_at, ended_at, title, provider, session_id),
        )
    )


def test_usage_analytics_returns_complete_desktop_contract(analytics_env):
    store, client = analytics_env
    now = time.time()

    # Current 7-day window: two providers for the same model + one providerless session.
    _seed_usage_session(
        store,
        "cur-large",
        started_at=now - 3600,
        ended_at=now - 1800,
        title="Heavy refactoring",
        model="deepseek-v4",
        provider="deepseek",
        input_tokens=400,
        output_tokens=200,
        cache_read_tokens=50,
        cache_write_tokens=25,
        reasoning_tokens=40,
        api_calls=4,
        estimated_cost=0.12,
    )
    _seed_usage_session(
        store,
        "cur-alt-provider",
        started_at=now - 7200,
        ended_at=None,
        title=None,
        model="deepseek-v4",
        provider="openrouter",
        input_tokens=100,
        output_tokens=50,
        cache_read_tokens=10,
        cache_write_tokens=5,
        reasoning_tokens=15,
        api_calls=2,
        estimated_cost=0.04,
    )
    _seed_usage_session(
        store,
        "cur-no-provider",
        started_at=now - 10800,
        title="Local session",
        model="qwen-local",
        provider=None,
        input_tokens=30,
        output_tokens=20,
        cache_read_tokens=0,
        cache_write_tokens=3,
        reasoning_tokens=0,
        api_calls=1,
    )
    # Auxiliary usage: one folded onto an existing (model, provider), one aux-only model.
    store.usage.record_auxiliary_usage(
        "cur-large",
        "compression",
        model="deepseek-v4",
        billing_provider="deepseek",
        tokens=TokenCounts(input_tokens=20, output_tokens=10, cache_read_tokens=5, reasoning_tokens=2),
        estimated_cost_usd=0.01,
    )
    store.usage.record_auxiliary_usage(
        "cur-large",
        "vision",
        model="gemini-3-flash",
        billing_provider="gemini",
        tokens=TokenCounts(input_tokens=80, output_tokens=20, cache_read_tokens=4, reasoning_tokens=1),
        estimated_cost_usd=0.02,
    )

    # Previous equal-length window: 7..14 days ago.
    _seed_usage_session(
        store,
        "prev-1",
        started_at=now - 10 * 86400,
        title="Previous window",
        model="deepseek-v4",
        provider="deepseek",
        input_tokens=200,
        output_tokens=100,
        cache_read_tokens=30,
        cache_write_tokens=12,
        reasoning_tokens=10,
        api_calls=3,
        estimated_cost=0.06,
    )
    # Older than 2x window (> 14 days ago): must be excluded from both current and previous.
    _seed_usage_session(
        store,
        "ancient-1",
        started_at=now - 20 * 86400,
        title="Ancient",
        model="deepseek-v4",
        provider="deepseek",
        input_tokens=9999,
        output_tokens=9999,
        cache_write_tokens=999,
        api_calls=99,
    )

    resp = client.get("/api/analytics/usage?days=7")
    assert resp.status_code == 200
    data = resp.json()

    assert data["period_days"] == 7

    # Totals: exact sums + derived total_tokens & avg_tokens_per_session.
    totals = data["totals"]
    assert totals["total_input"] == 530
    assert totals["total_output"] == 270
    assert totals["total_tokens"] == 800
    assert totals["total_cache_read"] == 60
    assert totals["total_cache_write"] == 33
    assert totals["total_reasoning"] == 55
    assert totals["total_sessions"] == 3
    assert totals["total_api_calls"] == 7
    assert totals["avg_tokens_per_session"] == pytest.approx(800 / 3)

    # Comparison previous_totals: strictly the previous 7-day window, with its own derived avg.
    prev = data["comparison"]["previous_totals"]
    assert prev["total_input"] == 200
    assert prev["total_output"] == 100
    assert prev["total_tokens"] == 300
    assert prev["total_cache_read"] == 30
    assert prev["total_cache_write"] == 12
    assert prev["total_reasoning"] == 10
    assert prev["total_sessions"] == 1
    assert prev["total_api_calls"] == 3
    assert prev["avg_tokens_per_session"] == pytest.approx(300.0)

    # Daily rows include cache_write_tokens and non-null counters.
    assert sum(row["cache_write_tokens"] for row in data["daily"]) == 33
    assert sum(row["input_tokens"] for row in data["daily"]) == 530
    assert sum(row["output_tokens"] for row in data["daily"]) == 270

    # by_model keeps (model, provider) distinct, includes cache & reasoning fields, and folds aux usage.
    by_pair = {(row["model"], row["provider"]): row for row in data["by_model"]}
    assert set(by_pair) == {
        ("deepseek-v4", "deepseek"),
        ("deepseek-v4", "openrouter"),
        ("qwen-local", ""),
        ("gemini-3-flash", "gemini"),
    }
    ds = by_pair[("deepseek-v4", "deepseek")]
    assert ds["input_tokens"] == 420
    assert ds["output_tokens"] == 210
    assert ds["cache_read_tokens"] == 55
    assert ds["cache_write_tokens"] == 25
    assert ds["reasoning_tokens"] == 42
    assert ds["sessions"] == 1
    assert ds["api_calls"] == 5

    or_row = by_pair[("deepseek-v4", "openrouter")]
    assert or_row["input_tokens"] == 100
    assert or_row["cache_write_tokens"] == 5

    vision = by_pair[("gemini-3-flash", "gemini")]
    assert vision["input_tokens"] == 80
    assert vision["output_tokens"] == 20
    assert vision["cache_read_tokens"] == 4
    assert vision["cache_write_tokens"] == 0
    assert vision["reasoning_tokens"] == 1
    assert vision["api_calls"] == 1

    # top_sessions: ordered by total tokens desc, carries full schema, excludes previous/ancient windows.
    top = data["top_sessions"]
    assert [row["session_id"] for row in top] == ["cur-large", "cur-alt-provider", "cur-no-provider"]
    assert top[0]["title"] == "Heavy refactoring"
    assert top[0]["model"] == "deepseek-v4"
    assert top[0]["provider"] == "deepseek"
    assert top[0]["ended_at"] is not None
    assert top[0]["input_tokens"] == 400
    assert top[0]["output_tokens"] == 200
    assert top[0]["cache_read_tokens"] == 50
    assert top[0]["cache_write_tokens"] == 25
    assert top[0]["reasoning_tokens"] == 40
    assert top[0]["api_calls"] == 4
    # Nullable title/ended_at preserved, missing billing_provider normalized to "".
    assert top[1]["title"] is None
    assert top[1]["ended_at"] is None
    assert top[2]["provider"] == ""


def test_usage_analytics_empty_current_window_still_reports_zero_totals_and_previous_window(analytics_env):
    store, client = analytics_env
    now = time.time()

    _seed_usage_session(
        store,
        "prev-only",
        started_at=now - 10 * 86400,
        title="Only in previous window",
        model="deepseek-v4",
        provider="deepseek",
        input_tokens=120,
        output_tokens=80,
        cache_read_tokens=10,
        cache_write_tokens=6,
        reasoning_tokens=4,
        api_calls=2,
    )

    resp = client.get("/api/analytics/usage?days=7")
    assert resp.status_code == 200
    data = resp.json()

    assert data["daily"] == []
    assert data["by_model"] == []
    assert data["top_sessions"] == []

    for key in (
        "total_input",
        "total_output",
        "total_tokens",
        "total_cache_read",
        "total_cache_write",
        "total_reasoning",
        "total_sessions",
        "total_api_calls",
        "avg_tokens_per_session",
    ):
        assert data["totals"][key] == 0

    prev = data["comparison"]["previous_totals"]
    assert prev["total_input"] == 120
    assert prev["total_output"] == 80
    assert prev["total_tokens"] == 200
    assert prev["total_cache_read"] == 10
    assert prev["total_cache_write"] == 6
    assert prev["total_reasoning"] == 4
    assert prev["total_sessions"] == 1
    assert prev["total_api_calls"] == 2
    assert prev["avg_tokens_per_session"] == pytest.approx(200.0)


def test_usage_analytics_empty_store_returns_numeric_zeros_not_nulls(analytics_env):
    _store, client = analytics_env

    resp = client.get("/api/analytics/usage?days=30")
    assert resp.status_code == 200
    data = resp.json()

    assert data["daily"] == []
    assert data["by_model"] == []
    assert data["top_sessions"] == []

    for bucket in (data["totals"], data["comparison"]["previous_totals"]):
        for key in (
            "total_input",
            "total_output",
            "total_tokens",
            "total_cache_read",
            "total_cache_write",
            "total_reasoning",
            "total_sessions",
            "total_api_calls",
            "avg_tokens_per_session",
        ):
            assert isinstance(bucket[key], (int, float))
            assert bucket[key] == 0


def test_usage_analytics_top_sessions_is_bounded(analytics_env):
    store, client = analytics_env
    now = time.time()

    for idx in range(60):
        _seed_usage_session(
            store,
            f"sess-{idx:03d}",
            started_at=now - 60 - idx,
            title=f"Session {idx}",
            model="deepseek-v4",
            provider="deepseek",
            input_tokens=(idx + 1) * 10,
            output_tokens=5,
            api_calls=1,
        )

    resp = client.get("/api/analytics/usage?days=7")
    assert resp.status_code == 200
    top = resp.json()["top_sessions"]
    assert len(top) == 50
    assert top[0]["session_id"] == "sess-059"
    assert top[-1]["session_id"] == "sess-010"
