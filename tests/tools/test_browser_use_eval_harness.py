"""Offline unit tests for repaired evals/browser_use arms (no model API, no CDP server)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_single_run():
    root = Path(__file__).resolve().parents[2]
    path = root / "evals" / "browser_use" / "single_run.py"
    spec = importlib.util.spec_from_file_location("bu_eval_single_run_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_arm_worktree_map_supports_visual_and_fails_fast_on_base(tmp_path):
    mod = _load_single_run()
    pr_tree = tmp_path / "pr_tree"
    pr_tree.mkdir()
    env = {"BUBENCH_PR_TREE": str(pr_tree)}
    for arm in ("pr", "prns", "visual"):
        assert mod.worktree_for_arm(arm, env) == str(pr_tree)

    # Retired built-in browser_* base arm cannot silently run against current tree.
    repo_root = Path(__file__).resolve().parents[2]
    with pytest.raises((SystemExit, ValueError, RuntimeError)):
        mod.worktree_for_arm("base", {"BUBENCH_BASE_TREE": str(repo_root), "BUBENCH_PR_TREE": str(pr_tree)})
    with pytest.raises((SystemExit, ValueError, RuntimeError)):
        mod.worktree_for_arm("base", {"BUBENCH_PR_TREE": str(pr_tree)})

    # A genuine historical checkout (non-stub browser_tool.py) with explicit BUBENCH_BASE_TREE is allowed.
    hist = tmp_path / "hist"
    (hist / "tools").mkdir(parents=True)
    (hist / "tools" / "browser_tool.py").write_text("def browser_click(ref): return ref\n", encoding="utf-8")
    assert mod.worktree_for_arm("base", {"BUBENCH_BASE_TREE": str(hist)}) == str(hist)

    with pytest.raises((KeyError, ValueError)):
        mod.worktree_for_arm("unknown_arm", env)


def test_arm_browser_config_uses_legal_cdp_key_and_workflow_mode(tmp_path, monkeypatch):
    mod = _load_single_run()
    for arm, expected_mode in (("pr", "classic"), ("prns", "classic"), ("visual", "visual")):
        bc = mod.browser_config_for_arm(arm, "http://127.0.0.1:9444")
        assert "backend" not in bc, "v52 removed browser.backend; eval must not write it"
        assert bc["cdp_url"] == "http://127.0.0.1:9444"
        assert bc["workflow"]["mode"] == expected_mode

    # Verify real Hermes config loader preserves workflow keys and migration drops legacy backend.
    import hermes_yaml as yaml
    from hermes_cli import config as hc
    home = tmp_path / "cfg_home"
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump({"browser": {"backend": "browser-use", "cdp_url": "http://127.0.0.1:9444",
                                   "workflow": {"mode": "visual", "max_requests": 88}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    hc._LOAD_CONFIG_CACHE.clear()
    hc._RAW_CONFIG_CACHE.clear()
    try:
        hc.migrate_config(interactive=False, quiet=True)
        hc._LOAD_CONFIG_CACHE.clear()
        cfg = hc.load_config()
        assert cfg["browser"]["workflow"]["mode"] == "visual"
        assert cfg["browser"]["workflow"]["max_requests"] == 88
        assert "backend" not in cfg["browser"]
    finally:
        hc._LOAD_CONFIG_CACHE.clear()
        hc._RAW_CONFIG_CACHE.clear()


def test_prns_patch_strips_helpers_digest_and_restores(monkeypatch):
    mod = _load_single_run()
    import tools.browser_use_cli as bu
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "classic"}})
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)

    before = bu._dynamic_schema_overrides()["description"]
    assert bu._HELPERS_DIGEST in before

    with mod.apply_arm_schema_overrides("prns", bu):
        prns_desc = bu._dynamic_schema_overrides()["description"]
        assert prns_desc == bu._description_header()
        assert bu._HELPERS_DIGEST not in prns_desc

    after = bu._dynamic_schema_overrides()["description"]
    assert after == before, "schema patch must be reverted after context exits"


def test_offline_self_check_and_cli_flag_without_api_key(monkeypatch, capsys, tmp_path):
    mod = _load_single_run()
    pr_tree = tmp_path / "pr_tree"
    pr_tree.mkdir()
    monkeypatch.setenv("BUBENCH_PR_TREE", str(pr_tree))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("BUBENCH_NOUS_TOKEN", raising=False)

    summary = mod.offline_self_check({"BUBENCH_PR_TREE": str(pr_tree)})
    assert summary["pr"]["mode"] == "classic" and summary["visual"]["mode"] == "visual"
    assert summary["visual"]["worktree"] == str(pr_tree)

    rc = mod.main(["--self-check"])
    assert rc in (0, None)
    out = capsys.readouterr().out
    parsed = json.loads(out[out.index("{"):])
    assert parsed["arms"]["pr"]["mode"] == "classic" and parsed["arms"]["visual"]["mode"] == "visual"
    assert parsed.get("schema_verified") is True

    # Plan §6.4: pin classic full, header-only and visual workflow full descriptions per arm.
    import tools.browser_use_cli as bu
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "classic"}})
    classic_full = bu._description_header() + bu._HELPERS_DIGEST
    with mod.apply_arm_schema_overrides("pr", bu):
        assert bu._dynamic_schema_overrides()["description"] == classic_full
    with mod.apply_arm_schema_overrides("prns", bu):
        assert bu._dynamic_schema_overrides()["description"] == bu._description_header()
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "visual"}})
    vis_desc = bu._dynamic_schema_overrides()["description"]
    assert vis_desc == bu._description_header() + bu._workflow_digest(bu._description_header()) + bu._HELPERS_DIGEST
