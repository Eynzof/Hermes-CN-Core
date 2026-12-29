"""Regression for #265: kernel failure copy (retry countdown, model-not-found,
failed-turn notices) resolves through the i18n catalog instead of hardcoded
English literals."""

from types import SimpleNamespace

import pytest

from agent import i18n
from agent.error_classifier import FailoverReason
from agent.turn_failure_copy import (
    FAILED_TURN_DISPLAY_KIND,
    nonretryable_copy,
    untyped_failed_turn_display_kind,
)
from agent.turn_recovery_autorecover import ladder_notice


def _agent_with_platform(platform: str) -> SimpleNamespace:
    return SimpleNamespace(platform=platform)


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "en")
    i18n.reset_language_cache()
    yield
    i18n.reset_language_cache()


def test_recovery_wait_key_renders_the_countdown():
    assert (
        i18n.t("gateway.errors.recovery_wait", "en", wait_s=15, cycle=1, total=5)
        == "⏳ Provider temporarily unavailable — retrying automatically in 15s "
        "(cycle 1/5)"
    )


def test_ladder_notice_appends_the_platform_stop_hint():
    assert ladder_notice(
        _agent_with_platform("telegram"), wait_s=15, cycle=1, total=5
    ).endswith("; send /stop to cancel")


def test_ladder_notice_for_cron_has_no_hint_suffix():
    notice = ladder_notice(_agent_with_platform("cron"), wait_s=15, cycle=1, total=5)
    assert notice == (
        "⏳ Provider temporarily unavailable — retrying automatically in 15s "
        "(cycle 1/5)"
    )
    assert ";" not in notice


def test_ladder_notice_for_desktop_says_press_esc():
    assert ladder_notice(
        _agent_with_platform("desktop"), wait_s=15, cycle=1, total=5
    ).endswith("; press Esc to stop")


def test_model_not_found_copy_is_english_by_default():
    copy = nonretryable_copy(
        SimpleNamespace(
            reason=FailoverReason.model_not_found, is_auth=False, retryable=False
        ),
        provider="openai",
        model="x",
        summary="404",
    )
    assert copy.startswith("Model 'x' isn't available on ")
    assert copy.endswith("\n\nProvider said: 404")


def test_model_not_found_copy_follows_the_active_language(monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    i18n.reset_language_cache()
    copy = nonretryable_copy(
        SimpleNamespace(
            reason=FailoverReason.model_not_found, is_auth=False, retryable=False
        ),
        provider="openai",
        model="x",
        summary="404",
    )
    assert copy.startswith("模型 'x' 在 ")


def test_untyped_failed_turn_display_kind_matches_the_active_language(monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    i18n.reset_language_cache()
    zh_notice = i18n.t("gateway.errors.failed_turn_notice", "zh")
    assert untyped_failed_turn_display_kind("assistant", zh_notice) == (
        FAILED_TURN_DISPLAY_KIND
    )