"""[CN-fork] P-231: core Chinese copy, managed defaults and live profile language changes."""

from __future__ import annotations

import logging
from pathlib import Path
from string import Formatter

import hermes_yaml as yaml
import pytest

from agent import i18n, i18n_layers
from agent.runtime_scope import bind_profile_scope
from hermes_cli.config import atomic_config_replace, is_managed, save_config
from hermes_cli.config_effective import load_user_config_effective


LOCALES = Path(__file__).resolve().parents[2] / "locales"
CN_OVERLAY = LOCALES / "_cn_zh.yaml"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    for name in ("HERMES_LANGUAGE", "HERMES_DESKTOP_MANAGED", "HERMES_MANAGED_DIR", "HERMES_BUNDLED_LOCALES"):
        monkeypatch.delenv(name, raising=False)
    i18n.reset_language_cache()
    yield root
    i18n.reset_language_cache()


def test_overlay_matches_english_format_contract():
    def fields(message):
        return {name for _, name, _, _ in Formatter().parse(message) if name is not None}

    raw = yaml.safe_load(CN_OVERLAY.read_text(encoding="utf-8"))
    assert not i18n_layers.non_text_leaves(raw)
    overlay = i18n_layers.flatten(raw)
    english = i18n_layers.parse_locale_file(LOCALES / "en.yaml")
    assert overlay and overlay.keys() <= english.keys()
    for key, message in overlay.items():
        assert fields(message) == fields(english[key]), key
        assert r"\n" not in message, key


def test_overlay_is_not_an_advertised_locale(caplog):
    with caplog.at_level(logging.WARNING):
        scanned = i18n_layers.scan_locale_dir(LOCALES)
        assert CN_OVERLAY not in {path for _, _, path in scanned}
        core = {lang for lang, surface, _ in scanned if surface == i18n_layers.CORE_SURFACE}
        assert core == set(i18n.SUPPORTED_LANGUAGES) == set(i18n.supported_languages())
        assert set(i18n.language_surfaces()) == {lang for lang, _, _ in scanned}
    assert not caplog.records


def test_chinese_layers_and_error_categories(home):
    key = "gateway.errors.no_credentials"
    base = i18n_layers.parse_locale_file(LOCALES / "zh.yaml")
    overlay = i18n_layers.parse_locale_file(CN_OVERLAY)
    message = i18n.t(key, lang="zh-CN")
    assert message == overlay[key] != base[key]
    assert "API Key" in message and "无法连接" not in message
    assert "上下文" in i18n.t("gateway.errors.context_overflow", lang="zh")
    assert i18n.t("approval.denied", lang="zh") == base["approval.denied"]
    assert i18n.t(key, lang="en") == i18n_layers.parse_locale_file(LOCALES / "en.yaml")[key]

    (home / "locales").mkdir()
    (home / "locales" / "zh.yaml").write_text(f"{key}: user\n", encoding="utf-8")
    i18n.reset_language_cache()
    assert i18n.t(key, lang="zh") == "user"
    pack = i18n_layers.register_pack("zh", i18n_layers.CORE_SURFACE, {key: "plugin"}, source="test")
    try:
        assert i18n.t(key, lang="zh") == "plugin"
    finally:
        i18n_layers.unregister_pack(pack)
    assert i18n.t(key, lang="zh") == "user"


@pytest.mark.parametrize("language", [None, "''", "'  '", "false", "42"])
def test_desktop_default_only_for_unset_language(home, monkeypatch, language):
    if language is not None:
        (home / "config.yaml").write_text(f"display:\n  language: {language}\n", encoding="utf-8")
    assert i18n.get_language() == "en"
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    assert i18n.get_language() == "zh"
    monkeypatch.setenv("HERMES_LANGUAGE", "ja")
    assert i18n.get_language() == "ja"


@pytest.mark.parametrize("managed", [False, True])
def test_desktop_respects_explicit_english_and_managed_policy(home, tmp_path, monkeypatch, managed):
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    target = home
    if managed:
        target = tmp_path / "policy"
        target.mkdir()
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(target))
        (home / "config.yaml").write_text("display:\n  language: fr\n", encoding="utf-8")
    (target / "config.yaml").write_text("display:\n  language: en\n", encoding="utf-8")
    assert i18n.get_language() == "en"
    monkeypatch.setenv("HERMES_LANGUAGE", "de")
    assert i18n.get_language() == "de"


def test_read_only_install_needs_no_starter_config(home, monkeypatch):
    (home / ".managed").touch()
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    assert is_managed()
    assert i18n.get_language() == "zh"
    assert not (home / "config.yaml").exists()


def test_save_changes_language_immediately_across_profiles(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    assert i18n.get_language() == "en"
    with bind_profile_scope(other):
        assert i18n.get_language() == "en"
        save_config({"display": {"language": "zh"}})
        assert i18n.get_language() == "zh"
    assert i18n.get_language() == "en"
    save_config({"display": {"language": "fr"}})
    assert i18n.get_language() == "fr"
    with bind_profile_scope(other):
        assert i18n.get_language() == "zh"
        save_config({"display": {"language": "en"}}, preserve_keys={("display", "language")})
        assert i18n.get_language() == "en"
    assert i18n.get_language() == "fr"
    save_config({"display": {"skin": "ares"}})
    assert i18n.get_language() == "en"


def test_same_tick_save_with_effective_config_cached(home, monkeypatch):
    from hermes_cli import config_backend

    save_config({"display": {"language": "zh"}})
    assert load_user_config_effective()["display"]["language"] == "zh"
    assert i18n.get_language() == "zh"
    # Simulate a filesystem that returned the same stat for two equal-size writes.
    version = config_backend.config_version(home / "config.yaml")
    monkeypatch.setattr(config_backend, "config_version", lambda path: version)
    save_config({"display": {"language": "en"}}, preserve_keys={("display", "language")})
    assert i18n.get_language() == "en"
    assert load_user_config_effective()["display"]["language"] == "en"


def test_explicit_default_and_removal_restore_desktop_fallback(monkeypatch):
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    assert i18n.get_language() == "zh"
    save_config({"display": {"language": "en"}}, preserve_keys={("display", "language")})
    assert i18n.get_language() == "en"
    save_config({"display": {"skin": "ares"}})
    assert i18n.get_language() == "zh"


def test_explicit_save_picks_up_language_already_written_by_another_client(home):
    assert i18n.get_language() == "en"
    settings = {"display": {"language": "zh"}}
    atomic_config_replace(home / "config.yaml", settings)
    save_config(settings, preserve_keys={("display", "language")})
    assert i18n.get_language() == "zh"
