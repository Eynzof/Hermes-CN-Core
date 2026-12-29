"""Picker aliases deduplicate Kimi IDs while preserving each endpoint's wire spelling."""

from unittest.mock import patch

from hermes_cli.model_search import model_alias_canonical, model_search_text
from hermes_cli.models import provider_model_ids


class TestModelAliasCanonical:
    def test_bare_k3_folds_to_public_slug(self):
        assert model_alias_canonical("k3") == "kimi-k3"
        assert model_alias_canonical("K3") == "kimi-k3"


class TestPickerMergeAliasDedup:
    def test_live_bare_k3_not_duplicated_against_curated_kimi_k3(self):
        """Coding Plan key: live returns bare ``k3``; curated has ``kimi-k3``.
        Keep the callable Code wire id when a public alias appears too."""
        with (
            patch(
                "hermes_cli.auth.resolve_api_key_provider_credentials",
                return_value={
                    "api_key": "sk-kimi-x",
                    "base_url": "https://api.kimi.com/coding",
                },
            ),
            patch(
                "providers.base.ProviderProfile.fetch_models",
                return_value=["k3", "kimi-k3", "kimi-for-coding"],
            ),
        ):
            out = provider_model_ids("kimi-coding")

        k3_rows = [m for m in out if model_alias_canonical(m) == "kimi-k3"]
        assert k3_rows == ["k3"], out
        assert out.count("kimi-for-coding") == 1


def test_kimi_search_and_picker_keep_endpoint_specific_wire_ids():
    from hermes_cli.models import probe_profile_catalog
    from providers import get_provider_profile

    profile = get_provider_profile("kimi-coding")
    for bare in ("k3.2-flash", "k3.1-pro", "k3.1-pro-highspeed"):
        public = f"kimi-{bare}"
        assert public in model_search_text(bare)
        assert bare in model_search_text(public)
        with patch("providers.base.ProviderProfile.fetch_models", return_value=[public, bare, "live-only"]):
            for url in ("https://api.kimi.com/coding", "https://API.KIMI.COM:443/coding/v1/", "https://api.kimi.ai/coding/v1"):
                code = probe_profile_catalog("kimi-coding", profile, "sk-kimi-test", url)
                assert [mid for mid in code if model_alias_canonical(mid) == public] == [bare]
                assert "live-only" in code
            for url in ("https://api.moonshot.cn/v1", "https://api.moonshot.ai/v1", "https://api.kimi.com/codingevil"):
                direct = probe_profile_catalog("kimi-coding", profile, "sk-test", url)
                assert [mid for mid in direct if model_alias_canonical(mid) == public] == [public]


def test_saved_kimi_code_endpoint_survives_empty_cache_and_failed_listing(monkeypatch):
    """A URL saved by setup can also enter the configured-relay branch of the picker."""
    from hermes_cli import models

    monkeypatch.setattr(models, "_get_model_config_dict", lambda: {
        "provider": "kimi-coding", "base_url": "https://api.kimi.com/coding",
    })
    monkeypatch.setattr(models, "_load_provider_models_cache", dict)
    monkeypatch.setattr(models, "_spawn_swr_refresh", lambda *_: None)
    monkeypatch.setattr(models, "_relay_model_catalog", lambda *_: None)
    picker = models.cached_provider_model_ids("kimi-coding", non_blocking=True)
    retry = provider_model_ids("kimi-coding")
    assert picker == retry
    assert picker[0] == models.get_default_model_for_provider("kimi-coding")
    assert "k3.2-flash" in picker and "kimi-k3.2-flash" not in picker
