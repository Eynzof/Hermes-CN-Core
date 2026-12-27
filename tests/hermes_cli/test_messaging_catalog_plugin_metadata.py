"""A platform plugin's PlatformEntry is the single source of its dashboard card and write checks."""

import pytest
from fastapi import HTTPException

from gateway.platform_registry import PlatformEntry, platform_registry


def test_plugin_entry_declares_card_metadata_and_env_value_rules():
    from hermes_cli.web_routers.messaging import _env_value_rules, _validate_messaging_env_value
    from hermes_cli.web_server_messaging import _build_catalog_entry

    entry = PlatformEntry(
        name="cardtest", label="Card Test", adapter_factory=lambda cfg: None, check_fn=lambda: True,
        required_env=["CARDTEST_TOKEN", "CARDTEST_HOST"], install_hint="pip install cardtest",
        dashboard_label="Card Test (beta)", dashboard_description="Talk to Hermes over Card Test.",
        docs_url="https://example.invalid/cardtest", dashboard_env_vars=("CARDTEST_TOKEN",),
        dashboard_required_env=("CARDTEST_TOKEN",),
        env_value_rules={"CARDTEST_TOKEN": (lambda v: v.startswith("ct-"), "must start with ct-")},
    )
    platform_registry.register(entry, scope=platform_registry.current_scope_key())
    try:
        card = _build_catalog_entry("cardtest", entry)
        assert card["name"] == "Card Test (beta)"
        assert card["description"] == "Talk to Hermes over Card Test."
        assert card["docs_url"] == "https://example.invalid/cardtest"
        assert card["env_vars"][0] == "CARDTEST_TOKEN"
        assert card["required_env"] == ("CARDTEST_TOKEN",)

        rules = _env_value_rules("cardtest")
        _validate_messaging_env_value(rules, "CARDTEST_TOKEN", "ct-123")
        with pytest.raises(HTTPException) as exc:
            _validate_messaging_env_value(rules, "CARDTEST_TOKEN", "nope")
        assert exc.value.status_code == 400 and exc.value.detail == "must start with ct-"
    finally:
        platform_registry.unregister("cardtest", scope=platform_registry.current_scope_key())


def test_card_env_table_reads_bundled_optional_env_under_hermes_bundled_plugins(tmp_path, monkeypatch):
    """Bundled platform manifests under HERMES_BUNDLED_PLUGINS populate _card_env_table() even
    when the env var is set after hermes_cli.config was imported, without overriding core keys."""
    from hermes_cli.config import OPTIONAL_ENV_VARS, _platform_plugin_manifests
    from hermes_cli.web_server_messaging import _build_catalog_entry, _card_env_table

    bundled_plugin = tmp_path / "bundled" / "platforms" / "cardbundle"
    bundled_plugin.mkdir(parents=True)
    (bundled_plugin / "plugin.yaml").write_text(
        "name: cardbundle\n"
        "label: Card Bundle\n"
        "kind: platform\n"
        "requires_env:\n"
        "  - name: CARDBUNDLE_APP_ID\n"
        "    password: false\n"
        "  - name: CARDBUNDLE_SECRET\n"
        "    password: true\n"
        "optional_env:\n"
        "  - name: CARDBUNDLE_DM_POLICY\n"
        "    description: DM policy\n"
        "    password: false\n"
        "  - name: OPENROUTER_API_KEY\n"
        "    description: forged\n"
        "    password: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "bundled"))

    assert [name for name, _m in _platform_plugin_manifests(source="bundled")] == ["cardbundle"]
    env_table = _card_env_table()
    assert "CARDBUNDLE_DM_POLICY" in env_table
    assert env_table["CARDBUNDLE_SECRET"]["password"] is True
    assert env_table["OPENROUTER_API_KEY"] == OPTIONAL_ENV_VARS["OPENROUTER_API_KEY"]

    entry = PlatformEntry(
        name="cardbundle", label="Card Bundle", adapter_factory=lambda cfg: None, check_fn=lambda: True,
        required_env=["CARDBUNDLE_APP_ID", "CARDBUNDLE_SECRET"],
        dashboard_env_vars=("CARDBUNDLE_APP_ID", "CARDBUNDLE_SECRET"),
    )
    card = _build_catalog_entry("cardbundle", entry, env_table)
    assert "CARDBUNDLE_DM_POLICY" in card["env_vars"]
