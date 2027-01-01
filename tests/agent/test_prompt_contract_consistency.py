"""System prompt blocks agree with tool schemas and carry no duplicate stateful rules."""


def test_edit_format_guidance_matches_replace_only_schema():
    from agent import coding_context as cc

    replace_text = cc._EDIT_FORMAT_GUIDANCE["replace"][1]
    assert "mode=" not in replace_text
    assert "old_string" in replace_text and "new_string" in replace_text
    assert "mode='patch'" in cc._EDIT_FORMAT_GUIDANCE["patch"][1]  # OpenAI V4A family keeps V4A

    mode = cc.RuntimeMode(profile=cc.CODING_PROFILE, surface="cli", cwd=__import__("pathlib").Path.cwd(), model="deepseek-v4.1-flash")
    prefix, _ws, _tr = mode.system_prompt_parts(valid_tool_names={"patch", "write_file"})
    assert prefix and "mode='replace'" not in prefix[0] and "mode='patch'" not in prefix[0]


def test_execution_guidance_never_names_absent_execute_code():
    from agent.prompt_builder import OPENAI_MODEL_EXECUTION_GUIDANCE, execution_guidance_text

    full = {"terminal", "execute_code", "read_file", "search_files"}
    assert execution_guidance_text(full) == OPENAI_MODEL_EXECUTION_GUIDANCE
    assert execution_guidance_text(None) == OPENAI_MODEL_EXECUTION_GUIDANCE

    text = execution_guidance_text({"terminal", "read_file", "search_files"})
    assert "execute_code" not in text
    assert "- Arithmetic, math, calculations → use terminal\n" in text

    only_code = execution_guidance_text({"execute_code"})
    assert "- Arithmetic, math, calculations → use execute_code\n" in only_code


def test_shell_hints_match_per_call_shell_mode_contract():
    from agent.oneshot_footprint import ONESHOT_CODING_GUIDANCE, ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE, ONESHOT_WINDOWS_BASH_SHELL_HINT
    from agent.prompt_builder import _WINDOWS_BASH_SHELL_HINT

    assert "NOT PowerShell" not in _WINDOWS_BASH_SHELL_HINT
    assert "pwsh" in _WINDOWS_BASH_SHELL_HINT
    for wrapper in ("mvn.cmd", "npm.cmd", "gradle.bat"):
        assert wrapper in _WINDOWS_BASH_SHELL_HINT
    assert "C:/" in _WINDOWS_BASH_SHELL_HINT

    assert "pwsh" in ONESHOT_WINDOWS_BASH_SHELL_HINT
    assert "mvn.cmd" in ONESHOT_WINDOWS_BASH_SHELL_HINT
    assert len(ONESHOT_WINDOWS_BASH_SHELL_HINT) <= 180

    assert "~6 lookups" not in ONESHOT_CODING_GUIDANCE
    assert "self.<buffer>" not in ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE


def test_stateful_guidance_deduplicated_across_blocks():
    from agent.coding_context import CODING_AGENT_GUIDANCE
    from agent.prompt_builder import VERIFICATION_DISCIPLINE_GUIDANCE

    assert "clear or consume transient state" in VERIFICATION_DISCIPLINE_GUIDANCE
    assert "clear or consume transient state" not in CODING_AGENT_GUIDANCE
    assert "repeated and interleaved calls" in CODING_AGENT_GUIDANCE
    assert "assert observable internal state invariants" in CODING_AGENT_GUIDANCE
    assert "workdir=..." in CODING_AGENT_GUIDANCE
