"""P-101: a model typed without ``--provider`` that several configured
providers declare.

Desktop re-sends a queued (or redirected-then-queued) message's model pick
as ``config.set model <name>`` with no ``--provider`` when the composer only
knows the model name.  ``switch_model`` step d.5 then found the model under
both ``micu`` and ``custom:Micu`` and failed with CLI copy ("Re-run with
--provider"), so the queued message never ran.

Two causes, pinned separately below:

* ``get_compatible_custom_providers`` re-lists each ``providers.<key>`` entry
  with ``provider_key=<key>``; step d.5 counted that copy as a second provider.
  Enzo's real config has a single ``providers.micu`` (name "Micu").
* With genuinely separate declarations, the live agent's provider is the
  runtime-resolved ``custom`` (no slug), so the old "current provider declares
  it" check never matched.  The session's endpoint and the UI's selected
  provider now pick one; only with no signal at all does the switch fail.

Hermetic: the resolution chain is mocked as in
``test_model_switch_configured_provider_routing.py``.
"""

import logging
from unittest.mock import patch

from hermes_cli.config import get_compatible_custom_providers
from hermes_cli.model_switch import _configured_provider_matches, switch_model

_ACCEPTED = {"accepted": True, "persist": True, "recognized": True, "message": None}
MODEL = "claude-opus-5-5"
RELAY = "https://relay.example/v1"
BACKUP = "https://backup.example/v1"


def _run_switch(
    *,
    current_provider,
    current_base_url="",
    user_providers=None,
    custom_providers=None,
    preferred_providers=None,
    explicit_provider="",
    raw_input=MODEL,
):
    with patch("hermes_cli.model_switch.resolve_alias", return_value=None), \
         patch("hermes_cli.model_switch.list_provider_models", return_value=[]), \
         patch("hermes_cli.model_switch.normalize_model_for_provider", side_effect=lambda model, provider: model), \
         patch("hermes_cli.models_validate.validate_requested_model", return_value=_ACCEPTED), \
         patch("hermes_cli.models.detect_provider_for_model", return_value=None), \
         patch("hermes_cli.model_switch.get_model_info", return_value=None), \
         patch("hermes_cli.model_switch.get_model_capabilities", return_value=None), \
         patch(
             "hermes_cli.runtime_provider.resolve_runtime_provider",
             return_value={"api_key": "***", "base_url": "http://resolved/v1", "api_mode": ""},
         ):
        return switch_model(
            raw_input=raw_input,
            current_provider=current_provider,
            current_model="old-model",
            current_base_url=current_base_url,
            explicit_provider=explicit_provider,
            user_providers=user_providers or {},
            custom_providers=custom_providers or [],
            preferred_providers=preferred_providers,
        )


def _single_mapping_config():
    """Enzo's shape: one keyed provider whose display name differs in case."""
    return {
        "providers": {
            "micu": {
                "name": "Micu",
                "base_url": RELAY,
                "api_key": "sk-test",
                "transport": "chat_completions",
                "model": MODEL,
                "models": [MODEL, "doubao-seed-2-1-lite-260915"],
            }
        }
    }


def _two_declarations(*, legacy_url=RELAY, mapped_url=RELAY):
    """A legacy ``custom_providers`` entry and a ``providers`` mapping, both
    declaring the model (the ``custom:Micu`` + ``micu`` pair)."""
    cfg = {
        "custom_providers": [
            {"name": "Micu", "base_url": legacy_url, "api_key": "sk-a", "models": {MODEL: {}}},
        ],
        "providers": {
            "micu": {
                "name": "micu",
                "base_url": mapped_url,
                "api_key": "sk-b",
                "transport": "chat_completions",
                "models": [MODEL],
            }
        },
    }
    return cfg["providers"], get_compatible_custom_providers(cfg)


class TestCompatCopyIsNotASecondProvider:
    def test_mapping_and_its_compat_copy_match_once(self):
        cfg = _single_mapping_config()
        compat = get_compatible_custom_providers(cfg)
        assert [entry.get("provider_key") for entry in compat] == ["micu"]

        assert _configured_provider_matches(MODEL, cfg["providers"], compat) == {"micu": MODEL}

    def test_runtime_custom_session_routes_to_the_mapping(self):
        cfg = _single_mapping_config()
        result = _run_switch(
            current_provider="custom",
            current_base_url=RELAY,
            user_providers=cfg["providers"],
            custom_providers=get_compatible_custom_providers(cfg),
        )

        assert result.success is True, result.error_message
        assert result.target_provider == "micu"
        assert result.new_model == MODEL
        assert result.ambiguous_providers == ()

    def test_legacy_entry_without_provider_key_still_counts(self):
        user_providers, compat = _two_declarations()

        assert _configured_provider_matches(MODEL, user_providers, compat) == {
            "micu": MODEL,
            "custom:Micu": MODEL,
        }


class TestAmbiguousDeclarations:
    def test_current_provider_alias_wins(self):
        user_providers, compat = _two_declarations(legacy_url=BACKUP)
        compat[0]["name"] = "Micu Backup"

        result = _run_switch(
            current_provider="custom:micu-backup",
            user_providers=user_providers,
            custom_providers=compat,
            preferred_providers=["micu"],
        )

        assert result.success is True, result.error_message
        assert result.target_provider == "custom:Micu Backup"

    def test_current_endpoint_wins_over_selection(self, caplog):
        user_providers, compat = _two_declarations(legacy_url=BACKUP)

        with caplog.at_level(logging.WARNING, logger="hermes_cli.model_switch"):
            result = _run_switch(
                current_provider="custom",
                current_base_url=BACKUP + "/",
                user_providers=user_providers,
                custom_providers=compat,
                preferred_providers=["micu"],
            )

        assert result.success is True, result.error_message
        assert result.target_provider == "custom:Micu"
        assert "declared by multiple configured providers" in caplog.text
        assert "using custom:Micu (current endpoint" in caplog.text

    def test_same_endpoint_uses_the_selected_provider(self, caplog):
        user_providers, compat = _two_declarations()

        with caplog.at_level(logging.WARNING, logger="hermes_cli.model_switch"):
            to_mapping = _run_switch(
                current_provider="custom",
                current_base_url=RELAY,
                user_providers=user_providers,
                custom_providers=compat,
                preferred_providers=["", "micu"],
            )
        to_legacy = _run_switch(
            current_provider="custom",
            current_base_url=RELAY,
            user_providers=user_providers,
            custom_providers=compat,
            preferred_providers=["custom:Micu"],
        )

        assert to_mapping.success is True, to_mapping.error_message
        assert to_mapping.target_provider == "micu"
        assert "using micu (selected provider micu)" in caplog.text
        assert to_legacy.success is True, to_legacy.error_message
        assert to_legacy.target_provider == "custom:Micu"

    def test_same_endpoint_without_selection_stays_on_that_endpoint(self):
        user_providers, compat = _two_declarations()

        result = _run_switch(
            current_provider="custom",
            current_base_url=RELAY,
            user_providers=user_providers,
            custom_providers=compat,
        )

        assert result.success is True, result.error_message
        assert result.target_provider in {"micu", "custom:Micu"}

    def test_selection_decides_when_session_is_elsewhere(self):
        user_providers, compat = _two_declarations(legacy_url=BACKUP)

        result = _run_switch(
            current_provider="openrouter",
            current_base_url="https://openrouter.ai/api/v1",
            user_providers=user_providers,
            custom_providers=compat,
            preferred_providers=["anthropic", "custom:Micu"],
        )

        assert result.success is True, result.error_message
        assert result.target_provider == "custom:Micu"

    def test_alias_matching_both_is_not_a_choice(self):
        # "custom:micu" is an alias of the mapping ("micu") AND of the legacy
        # entry ("Micu"); it must not silently pick either.
        user_providers, compat = _two_declarations(legacy_url=BACKUP)

        result = _run_switch(
            current_provider="openrouter",
            user_providers=user_providers,
            custom_providers=compat,
            preferred_providers=["custom:micu"],
        )

        assert result.success is False
        assert result.ambiguous_providers == ("custom:Micu", "micu")

    def test_no_signal_fails_and_names_the_candidates(self):
        user_providers, compat = _two_declarations(legacy_url=BACKUP)

        result = _run_switch(
            current_provider="openrouter",
            current_base_url="https://openrouter.ai/api/v1",
            user_providers=user_providers,
            custom_providers=compat,
        )

        assert result.success is False
        assert result.ambiguous_providers == ("custom:Micu", "micu")
        # CLI copy keeps its flag hint; surfaces with a picker render their own.
        assert "--provider" in result.error_message

    def test_explicit_provider_is_untouched(self):
        user_providers, compat = _two_declarations(legacy_url=BACKUP)

        result = _run_switch(
            current_provider="custom",
            current_base_url=BACKUP,
            explicit_provider="micu",
            user_providers=user_providers,
            custom_providers=compat,
            preferred_providers=["custom:Micu"],
        )

        assert result.success is True, result.error_message
        assert result.target_provider == "micu"
