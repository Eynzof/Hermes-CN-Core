"""coding-minimal preset: five core coding tools without dead schema weight, opt-in only."""

import json

from toolsets import resolve_toolset, validate_toolset


def test_coding_minimal_toolset_resolves_to_five_core_tools():
    assert validate_toolset("coding-minimal") is True
    tools = set(resolve_toolset("coding-minimal"))
    assert tools == {"terminal", "read_file", "write_file", "patch", "search_files"}
    assert "process_manage" not in tools
    assert "web_search" not in tools and "web_extract" not in tools and "todo_list" not in tools


def test_coding_minimal_preset_selectable_via_gateway_toolsets_policy(tmp_path):
    from gateway.session_policy import build_policy

    cfg = {"model": {"default": "m", "provider": "auto"}, "agent": {}, "platform_toolsets": {}}
    policy = build_policy({"model": "m", "source": "tool", "toolsets": ["coding-minimal"], "cwd": str(tmp_path)}, cfg)
    resolved = {t for name in policy.toolsets for t in resolve_toolset(name)}
    assert {"terminal", "read_file", "write_file", "patch", "search_files"} <= resolved
    assert "web_search" not in resolved and "process_manage" not in resolved and "todo_list" not in resolved


def test_coding_minimal_schema_bytes_smaller_than_default_coding_surface():
    import model_tools
    from tools.registry import discover_builtin_tools

    discover_builtin_tools()
    minimal = model_tools.get_tool_definitions(enabled_toolsets=["coding-minimal"], quiet_mode=True) or []
    names = {t["function"]["name"] for t in minimal}
    assert {"read_file", "write_file", "patch", "search_files"} <= names

    full_coding = model_tools.get_tool_definitions(enabled_toolsets=["coding"], quiet_mode=True) or []
    assert len(json.dumps(minimal)) < len(json.dumps(full_coding))
    # Default coding toolset still carries its web/process/todo tools (interactive default untouched).
    full_names = set(resolve_toolset("coding"))
    assert {"web_search", "process_manage", "todo_list"} <= full_names
