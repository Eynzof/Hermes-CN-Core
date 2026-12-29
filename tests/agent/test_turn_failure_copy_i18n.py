"""Regression for #265. Recovery and failed-turn messages follow the active language."""
from types import SimpleNamespace

import pytest

from agent import i18n
from agent.error_classifier import FailoverReason
from agent.turn_failure_copy import (
    FAILED_TURN_DISPLAY_KIND, FAILED_TURN_NOTICE, failed_turn_notice, nonretryable_copy,
    untyped_failed_turn_display_kind,
)
from agent.turn_recovery_autorecover import ladder_notice


@pytest.fixture(autouse=True)
def _chinese(monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    i18n.reset_language_cache()
    yield
    i18n.reset_language_cache()


@pytest.mark.parametrize("platform, hint", [
    ("desktop", "Esc"), ("telegram", "/stop"), ("api_server", "取消请求"), ("cron", ""),
])
def test_chinese_recovery_countdown(platform, hint):
    notice = ladder_notice(SimpleNamespace(platform=platform), wait_s=15, cycle=1, total=3)
    assert "15 秒" in notice and "1/3" in notice and "重试" in notice
    if hint:
        assert hint in notice
    else:
        assert notice == i18n.t("gateway.errors.recovery_wait", wait_s=15, cycle=1, total=3)
    assert "仍然不可用" in i18n.t("gateway.errors.recovery_gave_up", total=3)


def test_chinese_failed_turn_notices_preserve_legacy_display_kind():
    failed = failed_turn_notice([])
    partial = failed_turn_notice([{"role": "tool"}])
    automation = i18n.t("gateway.errors.automation_interrupted_notice")
    assert "未被处理" in failed and "部分操作" in partial and "自动投递" in automation
    for text in (failed, partial, automation, FAILED_TURN_NOTICE):
        assert untyped_failed_turn_display_kind("assistant", text) == FAILED_TURN_DISPLAY_KIND
        assert untyped_failed_turn_display_kind("user", text) is None


@pytest.mark.parametrize("platform", ["desktop", "cli"])
def test_model_not_found_gives_actionable_chinese_hint(platform):
    message = nonretryable_copy(
        SimpleNamespace(reason=FailoverReason.model_not_found, is_auth=False),
        provider="openai", model="missing", summary="404", prefix_suggestion="vendor/missing",
        agent=SimpleNamespace(platform=platform),
    )
    assert "模型" in message and "missing" in message and "404" in message
    assert "vendor/missing" in message and "服务商回复" in message and "Provider said" not in message
    if platform == "desktop":
        assert "模型选择" in message and "/model" not in message and "hermes model" not in message
    else:
        assert "/model" in message
