"""[CN-fork] P-213 (A08): offline P-028 allow_network=False enforcement across CLI & picker selection guards.

Ensures that with cold OpenRouter / models.dev caches and no offline pricing entry:
1. ``hermes_cli.cli_model_switch_mixin._confirm_expensive_model_switch``
2. ``hermes_cli.auth_model_picker._confirm_selection_guards`` (and ``_prompt_model_selection``)
3. ``hermes_cli.main._confirm_startup_expensive_model_override``
all pass ``allow_network=False`` so zero synchronous HTTP pricing fetches run, while known
expensive models (``openai/gpt-5.5-pro`` / high-cost ``ModelInfo``) and data-policy tiers
(``muse-spark-1.2-contributor``) still enforce their confirmation prompts offline.
"""

from __future__ import annotations

import builtins
import sys
from types import SimpleNamespace

import pytest

from agent import model_metadata, model_metadata_http, models_dev
from agent.models_dev import ModelInfo
from hermes_cli import auth_model_picker, cli_model_switch_mixin, main as hermes_main
from hermes_cli.model_switch import ModelSwitchResult


UNPRICED_MODEL = "unpriced/cold-cache-probe-p213"
EXPENSIVE_MODEL = "openai/gpt-5.5-pro"
DATA_POLICY_MODEL = "muse-spark-1.2-contributor"


@pytest.fixture
def cold_offline_guard_env(tmp_path, monkeypatch):
    """Reset in-memory/disk metadata & models.dev caches and record/block every outbound HTTP probe."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(model_metadata, "_model_metadata_cache", {})
    monkeypatch.setattr(model_metadata, "_model_metadata_cache_time", 0.0)
    monkeypatch.setattr(models_dev, "_models_dev_cache", {})
    monkeypatch.setattr(models_dev, "_models_dev_cache_time", 0.0)
    monkeypatch.setattr(models_dev, "_models_dev_retry_after", 0.0)

    http_calls: list[tuple[str, tuple, dict]] = []

    def _forbid_metadata_http(*args, **kwargs):
        http_calls.append(("model_metadata_http.get", args, kwargs))
        raise RuntimeError("offline: model_metadata_http.get blocked by P-028")

    def _forbid_models_dev_http(*args, **kwargs):
        http_calls.append(("models_dev.requests.get", args, kwargs))
        raise RuntimeError("offline: models_dev.requests.get blocked by P-028")

    monkeypatch.setattr(model_metadata_http, "get", _forbid_metadata_http)
    monkeypatch.setattr(models_dev.requests, "get", _forbid_models_dev_http)
    return http_calls


class _DummyCLI(cli_model_switch_mixin.CLIModelSwitchMixin):
    base_url = "https://openrouter.ai/api/v1"
    api_key = "sk-or-test"
    agent = None


def test_cli_model_switch_confirm_never_fetches_pricing_on_cold_cache(cold_offline_guard_env, monkeypatch):
    """_confirm_expensive_model_switch must pass allow_network=False on unpriced models."""
    prompted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli_model_switch_mixin,
        "_ask_switch_anyway",
        lambda _cli, title, msg: prompted.append((title, msg)) or False,
    )

    cli = _DummyCLI()
    unpriced = ModelSwitchResult(
        success=True,
        new_model=UNPRICED_MODEL,
        target_provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
        model_info=None,
    )
    assert cli._confirm_expensive_model_switch(unpriced) is True
    assert cold_offline_guard_env == []
    assert prompted == []

    # Known expensive model still prompts offline.
    expensive = ModelSwitchResult(
        success=True,
        new_model=EXPENSIVE_MODEL,
        target_provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
        model_info=ModelInfo(
            id=EXPENSIVE_MODEL,
            name=EXPENSIVE_MODEL,
            family="",
            provider_id="openrouter",
            cost_input=50.0,
            cost_output=200.0,
        ),
    )
    assert cli._confirm_expensive_model_switch(expensive) is False
    assert cold_offline_guard_env == []
    assert len(prompted) == 1
    assert "EXPENSIVE MODEL WARNING" in prompted[0][1]

    # Data-policy tier still prompts offline.
    data_policy = ModelSwitchResult(
        success=True,
        new_model=DATA_POLICY_MODEL,
        target_provider="custom",
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        model_info=None,
    )
    assert cli._confirm_expensive_model_switch(data_policy) is False
    assert cold_offline_guard_env == []
    assert len(prompted) == 2
    assert "train" in prompted[1][1].lower()


def test_auth_model_picker_guards_never_fetch_pricing_on_cold_cache(cold_offline_guard_env, monkeypatch):
    """_confirm_selection_guards and _prompt_model_selection must stay offline while enforcing known guards."""
    prompts: list[str] = []
    answers = iter(["n", "y", "n"])

    def _fake_input(prompt=""):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(builtins, "input", _fake_input)

    # Cold-cache unpriced model: 0 outbound HTTP calls, no prompt.
    assert auth_model_picker._confirm_selection_guards(
        UNPRICED_MODEL,
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
    ) is True
    assert cold_offline_guard_env == []
    assert prompts == []

    # Known expensive model still triggers confirmation offline (first declined, then accepted).
    assert auth_model_picker._confirm_selection_guards(
        EXPENSIVE_MODEL,
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
    ) is False
    assert auth_model_picker._confirm_selection_guards(
        EXPENSIVE_MODEL,
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
    ) is True
    assert cold_offline_guard_env == []
    assert len(prompts) == 2

    # End-to-end through _prompt_model_selection (no-curses fallback): unpriced succeeds offline,
    # data-policy model still prompts and respects refusal.
    monkeypatch.setattr("hermes_cli.curses_ui.curses_radiolist", lambda *a, **k: (_ for _ in ()).throw(ImportError()))
    picker_and_confirm_inputs = iter(["1", "2", "n"])
    monkeypatch.setattr(
        builtins,
        "input",
        lambda prompt="": (prompts.append(prompt), next(picker_and_confirm_inputs))[1],
    )

    chosen_unpriced = auth_model_picker._prompt_model_selection(
        [UNPRICED_MODEL, DATA_POLICY_MODEL],
        confirm_provider="openrouter",
        confirm_base_url="https://openrouter.ai/api/v1",
        confirm_api_key="sk-or-test",
    )
    assert chosen_unpriced == UNPRICED_MODEL
    assert cold_offline_guard_env == []
    assert prompts[-1].startswith("Choice [1-")

    chosen_policy = auth_model_picker._prompt_model_selection(
        [UNPRICED_MODEL, DATA_POLICY_MODEL],
        confirm_provider="openrouter",
        confirm_base_url="https://openrouter.ai/api/v1",
        confirm_api_key="sk-or-test",
    )
    assert chosen_policy is None
    assert cold_offline_guard_env == []
    assert prompts[-1] == "Switch anyway? [y/N]: "


def test_startup_model_override_guard_never_fetches_pricing_on_cold_cache(cold_offline_guard_env, monkeypatch):
    """_confirm_startup_expensive_model_override must pass allow_network=False while keeping known guards."""
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"model": {}, "security": {}})
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    # Cold-cache unpriced model: 0 outbound HTTP calls, does not exit.
    hermes_main._confirm_startup_expensive_model_override(
        SimpleNamespace(model=UNPRICED_MODEL, provider="openrouter")
    )
    assert cold_offline_guard_env == []

    # Known expensive model still refuses in non-interactive mode offline.
    with pytest.raises(SystemExit) as exc_info:
        hermes_main._confirm_startup_expensive_model_override(
            SimpleNamespace(model=EXPENSIVE_MODEL, provider="openrouter")
        )
    assert exc_info.value.code == 1
    assert cold_offline_guard_env == []

    # Data-policy tier still refuses in non-interactive mode offline.
    with pytest.raises(SystemExit) as exc_info:
        hermes_main._confirm_startup_expensive_model_override(
            SimpleNamespace(model=DATA_POLICY_MODEL, provider="custom")
        )
    assert exc_info.value.code == 1
    assert cold_offline_guard_env == []
