"""browser.workflow.* config defaults, config set roundtrip and migration preservation."""

from __future__ import annotations

from pathlib import Path

import hermes_yaml as yaml


def test_default_workflow_config_matches_spec():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    wf = DEFAULT_CONFIG["browser"]["workflow"]
    assert wf["mode"] == "classic"
    assert wf["viewport"] == {"width": 1280, "height": 720}
    assert wf["device_scale_factor"] == 1
    assert wf["image_edge"] == 1024
    assert wf["frame_seconds"] == 180
    assert wf["attach_unchanged_image"] is False
    assert wf["history_images"] == 3
    assert wf["history_window_mode"] == "eviction_aligned"
    assert wf["batch_timeout_s"] == 120
    assert wf["max_requests"] == 0
    assert wf["require_final_result"] is False
    assert wf["upload_allowed_roots"] == []
    assert wf["max_upload_mb"] == 100
    assert wf["upload_ledger"] is False
    assert wf["connection_guard"] is False
    assert wf["guard"] == {"forbidden_labels": [], "preserve_prefilled": False}


def test_config_set_and_load_preserves_workflow_nested_keys(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli import config as hc

    hc._LOAD_CONFIG_CACHE.clear()
    hc._RAW_CONFIG_CACHE.clear()
    try:
        hc.set_config_value("browser.workflow.mode", "visual")
        hc.set_config_value("browser.workflow.max_requests", "120")
        hc.set_config_value("browser.workflow.viewport.width", "1440")
        hc.set_config_value("browser.workflow.guard.preserve_prefilled", "true")

        cfg = hc.load_config()
        wf = cfg["browser"]["workflow"]
        assert wf["mode"] == "visual"
        assert wf["max_requests"] == 120
        assert wf["viewport"]["width"] == 1440 and wf["viewport"]["height"] == 720
        assert wf["guard"]["preserve_prefilled"] is True and wf["guard"]["forbidden_labels"] == []

        # Raw user document also keeps the values through writer seam.
        raw = hc.read_user_config_raw()
        assert raw["browser"]["workflow"]["mode"] == "visual"
    finally:
        hc._LOAD_CONFIG_CACHE.clear()
        hc._RAW_CONFIG_CACHE.clear()


def test_workflow_survives_v52_browser_migration(tmp_path, monkeypatch):
    from hermes_cli import config as hc

    home = tmp_path / "mig_home"
    home.mkdir()
    cfg_path = home / "config.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "_config_version": 51,
        "browser": {"backend": "browser-use", "workflow": {"mode": "visual", "upload_ledger": True}},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    hc._LOAD_CONFIG_CACHE.clear()
    hc._RAW_CONFIG_CACHE.clear()
    try:
        hc.migrate_config(interactive=False, quiet=True)
        hc._LOAD_CONFIG_CACHE.clear()
        cfg = hc.load_config()
        assert "backend" not in cfg["browser"]
        assert cfg["browser"]["workflow"]["mode"] == "visual"
        assert cfg["browser"]["workflow"]["upload_ledger"] is True
    finally:
        hc._LOAD_CONFIG_CACHE.clear()
        hc._RAW_CONFIG_CACHE.clear()
