"""The seeded SOUL.md: its source of truth, and the legacy-Chinese-template upgrade."""

import os


def test_default_soul_matches_identity_and_has_no_hardcoded_chinese():
    from pathlib import Path
    from agent.prompt_builder import DEFAULT_AGENT_IDENTITY
    from hermes_cli.default_soul import DEFAULT_SOUL_MD

    assert DEFAULT_SOUL_MD == DEFAULT_AGENT_IDENTITY
    assert "Always respond in Chinese." not in DEFAULT_SOUL_MD
    shipped = (Path(__file__).resolve().parents[2] / "default" / "SOUL.md").read_text(encoding="utf-8")
    assert shipped == DEFAULT_SOUL_MD


def test_upgrades_legacy_chinese_seeded_soul_but_not_user_edited(tmp_path):
    from unittest.mock import patch as _patch
    from hermes_cli.config import ensure_hermes_home
    from hermes_cli.default_soul import (
        DEFAULT_SOUL_MD, _LEGACY_TEMPLATE_SOULS, is_legacy_template_soul,
    )

    legacy = DEFAULT_SOUL_MD.replace("not by default.", "not by default. Always respond in Chinese.")
    assert "Always respond in Chinese." in legacy
    assert legacy in _LEGACY_TEMPLATE_SOULS
    assert is_legacy_template_soul(legacy)
    assert is_legacy_template_soul(legacy.replace("\u2014", "--"))

    with _patch.dict(os.environ, {"HERMES_HOME": str(tmp_path)}):
        soul = tmp_path / "SOUL.md"
        soul.write_text(legacy, encoding="utf-8")
        ensure_hermes_home()
        assert soul.read_text(encoding="utf-8") == DEFAULT_SOUL_MD

    # A user-edited SOUL.md mentioning the old directive is never touched.
    customized_dir = tmp_path / "custom"
    customized_dir.mkdir()
    customized = legacy + "\nAlso: answer in bullet points."
    assert not is_legacy_template_soul(customized)
    with _patch.dict(os.environ, {"HERMES_HOME": str(customized_dir)}):
        soul = customized_dir / "SOUL.md"
        soul.write_text(customized, encoding="utf-8")
        ensure_hermes_home()
        assert soul.read_text(encoding="utf-8") == customized
