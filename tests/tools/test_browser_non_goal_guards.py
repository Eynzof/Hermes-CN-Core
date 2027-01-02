"""Non-goal invariants: no browser_click/tool fan-out, no Source, no bash/js, no sandbox-exec."""

from __future__ import annotations

from toolsets import TOOLSETS, _HERMES_CORE_TOOLS
from tools import browser_tool, browser_use_cli as bu
from tools.code_execution_tool import SANDBOX_ALLOWED_TOOLS
from tools.hosted_tool_policy import HOSTED_TOOL_ALLOWLIST
import model_tools


def test_core_browser_tool_names_unchanged():
    core_browser = {n for n in _HERMES_CORE_TOOLS if n.startswith("browser_")}
    assert core_browser == {"browser_exec", "browser_cdp", "browser_dialog", "browser_vault"}

    from toolsets import resolve_toolset
    resolved = set(resolve_toolset("browser") or [])
    browser_names = {n for n in resolved if n.startswith("browser_")}
    assert browser_names == {"browser_exec", "browser_cdp", "browser_dialog", "browser_vault"}
    assert "browser_click" not in resolved
    assert not any(n.startswith("browser_") and n not in core_browser for n in TOOLSETS.get("browser", []))

    from tools.registry import registry
    entry = registry.get_entry("browser_click")
    assert entry is None or entry.toolset != "browser-use"


def test_old_updater_stub_and_camofox_names_not_shadowed():
    assert not hasattr(browser_tool, "browser_click")
    assert not hasattr(browser_tool, "browser_navigate")
    from tools.registry import registry
    # camofox owns browser_* names in its own plugin toolset; core registry must not claim them in browser/browser-use.
    for name in ("browser_click", "browser_type", "browser_snapshot"):
        e = registry.get_entry(name)
        assert e is None or e.toolset == "camofox"


def test_execute_code_and_hosted_policy_still_block_browser():
    assert not any(name.startswith("browser") for name in SANDBOX_ALLOWED_TOOLS)
    assert "browser_exec" not in HOSTED_TOOL_ALLOWLIST
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    deny = DEFAULT_CONFIG["code_execution"]["deny_tools"]
    assert "browser_*" in deny or "browser_exec" in deny


def test_terminal_surface_gate_and_hosted_refusal_intact():
    td = {"type": "function", "function": {"name": "browser_exec", **bu._dynamic_schema_overrides()}}
    assert model_tools._rewrite_browser_exec(td, {"browser_exec"}) is None
    assert model_tools._rewrite_browser_exec(td, {"browser_exec", "terminal"}) is not None


def test_no_non_goal_params_or_env_switches(monkeypatch):
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "visual"}})
    ov = bu._dynamic_schema_overrides()
    props = ov["parameters"]["properties"]
    for forbidden in ("language", "interface", "sandbox_exec", "isolation", "strict_visual"):
        assert forbidden not in props

    from hermes_cli.config_defaults import DEFAULT_CONFIG
    wf = DEFAULT_CONFIG["browser"]["workflow"]
    assert wf["mode"] == "classic"
    for forbidden in ("strict_visual", "history_token_budget", "sandbox_exec", "isolation"):
        assert forbidden not in wf
    # Non-secret workflow config never creates HERMES_* env bridge keys
    from hermes_cli.config import OPTIONAL_ENV_VARS
    assert not any("WORKFLOW" in k and "BROWSER" in k for k in OPTIONAL_ENV_VARS)
