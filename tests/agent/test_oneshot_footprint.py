"""One-shot sessions (``hermes chat -q``) trim the self-improvement prompt footprint.

Across 21 one-shot benchmark trajectories the agent created 7 skills and patched a bundled one
mid-task, spent 37 of ~215 tool calls on skill_view/skill_manage, and spawned review subagents of
its own work. None of that has a consumer in a finite run. The marker is the same
``HERMES_SINGLE_QUERY_SESSION`` the approval gate and delegation dispatcher read, so an interactive
session — the control in every test here — keeps the full surface.
"""

import pytest

from agent import oneshot_footprint
from agent.prompt_builder import build_skills_system_prompt


@pytest.fixture(autouse=True)
def _eager_tool_surface():
    """Pin the tool-search deferral off: these tests read the tool list itself, not the
    whole-surface budget (surface cap 0, connectors off, defer legs out of reach)."""
    from hermes_constants import get_hermes_home
    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "tools:\n"
        "  connectors:\n"
        "    enabled: false\n"
        "  tool_search:\n"
        "    enabled: auto\n"
        "    surface_budget_tokens: 0\n"
        "    defer_max_tools: 0\n"
        "    defer_max_tokens: 200000\n"
        "    auto_context_ratio: 1.0\n",
        encoding="utf-8")


@pytest.fixture
def oneshot(monkeypatch):
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")


def _tools(*names):
    return [{"type": "function", "function": {"name": n}} for n in names]


def test_oneshot_skills_prompt_drops_authoring_coaching(oneshot, interactive_prompt, tmp_path):
    """-q: a skills prompt that neither asks to save/patch skills nor pushes process skills; skill reading
    stays. The interactive prompt for the same skills dir is the control."""
    prompt = build_skills_system_prompt(available_tools={"skill_view", "skills_list"}, skills_dir_override=_skills_dir(tmp_path))
    assert "demo-skill" in prompt and "skill_view" in prompt
    assert "skill_manage" not in prompt and "save a hard-won workflow as a new skill" not in prompt
    assert "skill_manage" in interactive_prompt and "save a hard-won workflow as a new skill" in interactive_prompt


def _skills_dir(tmp_path):
    d = tmp_path / "skills" / "misc" / "demo-skill"
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo skill for tests.\n---\n# Demo\n", encoding="utf-8")
    return tmp_path / "skills"


@pytest.fixture
def interactive_prompt(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    prompt = build_skills_system_prompt(available_tools={"skill_view", "skills_list", "skill_manage"},
                                        skills_dir_override=_skills_dir(tmp_path))
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    return prompt


def test_oneshot_delegation_budget_charges_total_children_then_refuses(oneshot, monkeypatch):
    from tools import delegate_tool

    monkeypatch.setattr(delegate_tool, "_get_oneshot_max_children", lambda: 2)
    parent = type("P", (), {})()
    assert delegate_tool._oneshot_spawn_budget(parent, 1) is None
    assert delegate_tool._oneshot_spawn_budget(parent, 1) is None
    err = delegate_tool._oneshot_spawn_budget(parent, 1)
    assert err and "oneshot_max_children" in err
    # Interactive sessions are never charged, whatever the count.
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION")
    assert delegate_tool._oneshot_spawn_budget(parent, 50) is None


def test_gateway_owned_oneshot_session_keeps_skill_manage_and_takes_its_prompt_from_the_frozen_policy(tmp_path, monkeypatch):
    """The gateway daemon never has the client's HERMES_SINGLE_QUERY_SESSION: a `chat -q` session it owns is
    one-shot by its frozen ``oneshot`` source, so it gets the one-shot skills prompt; its tool list still offers
    skill_manage (one-shots may author skills). An interactive session's policy wins over a stray daemon env
    marker, keeping its system prompt (the prompt-cache prefix) unchanged."""
    from gateway.session_local_inventory import _policy_tools
    from gateway.session_policy import build_policy, policy_scope

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    skills = _skills_dir(tmp_path)

    def shape(source):
        policy = build_policy({"source": source, "cwd": str(tmp_path), "model": "m"}, {})
        with policy_scope(policy):
            names = {t["function"]["name"] for t in _policy_tools(policy, {})[1]}
            prompt = build_skills_system_prompt(available_tools={"skill_view", "skills_list", "skill_manage"},
                                                skills_dir_override=skills)
        return names, prompt

    names, prompt = shape("oneshot")
    assert "skill_manage" in names
    assert prompt.startswith(oneshot_footprint.ONESHOT_SKILLS_LOAD_GUIDANCE) and "offer to save as a skill" not in prompt

    interactive = build_skills_system_prompt(available_tools={"skill_view", "skills_list", "skill_manage"},
                                             skills_dir_override=skills)
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")  # inherited by a daemon a -q client auto-started
    assert shape("cli")[1] == interactive


# ── WS-5: one-shot system prompt diet ─────────────────────────────────────────
def _prompt_agent(**overrides):
    from types import SimpleNamespace
    base = dict(
        load_soul_identity=False, skip_context_files=True,
        valid_tool_names=["terminal", "memory", "session_search", "skill_manage"],
        _task_completion_guidance=False, _tool_use_enforcement=False, _environment_probe=False,
        _kanban_worker_guidance="", _memory_store=None, _memory_manager=None,
        model="", provider="", platform="cli", pass_session_id=False, session_id="",
        _emit_status=lambda *_a, **_k: None,
        _memory_enabled=True, _user_profile_enabled=True,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_oneshot_prompt_drops_self_improvement_help_and_profile_blocks(monkeypatch):
    from agent import system_prompt as sp
    from agent.prompt_builder import build_memory_guidance

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    one = sp.build_system_prompt_parts(_prompt_agent())
    full_one = "\n\n".join(p for p in one.values() if p)
    assert sp.HERMES_AGENT_HELP_GUIDANCE_NO_SKILLS not in full_one
    assert sp.HERMES_AGENT_HELP_GUIDANCE not in full_one
    assert sp.SESSION_SEARCH_GUIDANCE not in full_one
    assert sp.SKILLS_GUIDANCE not in full_one
    assert "Active Hermes profile:" not in full_one
    mem = build_memory_guidance(True, True, skill_manage_available=True)
    assert mem not in full_one

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    control = sp.build_system_prompt_parts(_prompt_agent())
    full_ctl = "\n\n".join(p for p in control.values() if p)
    assert sp.SESSION_SEARCH_GUIDANCE in full_ctl
    assert sp.SKILLS_GUIDANCE in full_ctl
    assert "Active Hermes profile:" in full_ctl
    assert len(full_one) < len(full_ctl)


def test_oneshot_cli_platform_hint_is_compact(monkeypatch):
    from agent import system_prompt as sp
    from agent.oneshot_footprint import ONESHOT_CLI_PLATFORM_HINT

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    agent = _prompt_agent(platform="cli")
    hint = sp.platform_hint(agent)
    assert hint == ONESHOT_CLI_PLATFORM_HINT
    assert "MEDIA:" not in hint
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    assert sp.platform_hint(_prompt_agent(platform="cli")) != ONESHOT_CLI_PLATFORM_HINT


def test_oneshot_coding_skills_prompt_demotes_non_coding_categories(monkeypatch, tmp_path):
    from agent import system_prompt as sp

    skills = tmp_path / "skills"
    music = skills / "music" / "song-skill"
    music.mkdir(parents=True)
    (music / "SKILL.md").write_text(
        "---\nname: song-skill\ndescription: MUSIC-SKILL-UNIQUE-DESC\n---\n# Song\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setattr(sp, "_agent_skills_dir", lambda _agent: skills)

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    on = sp._skills_prompt(_prompt_agent(valid_tool_names=["skills_list", "skill_view", "skill_manage"]))
    assert "song-skill" in on
    assert "MUSIC-SKILL-UNIQUE-DESC" not in on
    assert "[names only]" in on

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    ctl = sp._skills_prompt(_prompt_agent(valid_tool_names=["skills_list", "skill_view", "skill_manage"]))
    assert "MUSIC-SKILL-UNIQUE-DESC" in ctl


# ── P-096: one-shot system-prompt diet (hermes_defection.md H-5) ───────────────────────────────
# Measured: the one-shot coding system prompt was 7,472 chars vs 1,724 for the control client —
# a fixed instruction tax on the first (uncached) request of a finite run. The one-shot prompt now
# carries the same rules in compact form and stays under 4,000 chars.

def _many_skills(tmp_path, count=24):
    """A skills tree shaped like the bundled catalog: described skills in several categories."""
    skills = tmp_path / "skills"
    for index in range(count):
        category = ("autonomous-ai-agents", "software-development", "research", "productivity")[index % 4]
        skill = skills / category / f"demo-skill-{index:02d}"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: demo-skill-{index:02d}\ndescription: DEMO-DESCRIPTION-{index:02d} that is long enough to matter\n---\n# Demo\n",
            encoding="utf-8",
        )
    return skills


def _code_workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    return workspace


def test_oneshot_guidance_blocks_stay_compact():
    from agent.oneshot_footprint import (
        ONESHOT_CODING_GUIDANCE, ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE,
        ONESHOT_TASK_COMPLETION_GUIDANCE, ONESHOT_WINDOWS_BASH_SHELL_HINT,
    )
    from agent.coding_context import CODING_AGENT_GUIDANCE
    from agent.prompt_builder import PARALLEL_TOOL_CALL_GUIDANCE, TASK_COMPLETION_GUIDANCE

    assert len(ONESHOT_TASK_COMPLETION_GUIDANCE) <= 300 < len(TASK_COMPLETION_GUIDANCE)
    assert len(ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE) <= 230 < len(PARALLEL_TOOL_CALL_GUIDANCE)
    assert len(ONESHOT_CODING_GUIDANCE) <= 850 < len(CODING_AGENT_GUIDANCE)
    assert len(ONESHOT_WINDOWS_BASH_SHELL_HINT) <= 260
    # the rules that carried the measured wins survive the diet
    assert "patch" in ONESHOT_CODING_GUIDANCE and "Converge" in ONESHOT_CODING_GUIDANCE
    assert "Stateful classes" in ONESHOT_CODING_GUIDANCE and "Maven" in ONESHOT_CODING_GUIDANCE
    assert "Parallel" in ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE


def test_oneshot_coding_prompt_uses_the_compact_brief_and_one_line_workspace(monkeypatch, tmp_path):
    from agent import coding_context as cc
    from agent import system_prompt as sp
    from agent.oneshot_footprint import ONESHOT_CODING_GUIDANCE

    workspace = _code_workspace(tmp_path)
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    agent = _prompt_agent(valid_tool_names=["terminal", "read_file", "patch", "write_file", "search_files"])

    parts = sp.build_system_prompt_parts(agent)
    full = "\n\n".join(p for p in parts.values() if p)
    assert ONESHOT_CODING_GUIDANCE in full
    assert cc.CODING_AGENT_GUIDANCE not in full
    assert "Workspace: " in full and cc.WORKSPACE_BLOCK_HEADER not in full
    assert len(parts["context"]) < 400  # the workspace snapshot is one line

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    control = sp.build_system_prompt_parts(_prompt_agent(
        valid_tool_names=["terminal", "read_file", "patch", "write_file", "search_files"]))
    control_full = "\n\n".join(p for p in control.values() if p)
    # the interactive brief keeps its long form (its todo_list sentence is swapped, not the block)
    assert "You are a coding agent pairing with the user inside their codebase." in control_full
    assert cc.WORKSPACE_BLOCK_HEADER in control_full


def test_compact_workspace_block_is_one_line_and_keeps_the_facts(tmp_path):
    from agent.coding_context import build_coding_workspace_block

    workspace = _code_workspace(tmp_path)
    compact = build_coding_workspace_block(workspace, compact=True)
    assert compact.startswith(f"Workspace: {workspace}")
    assert "Project: pyproject.toml" in compact
    assert "\n" not in compact
    full = build_coding_workspace_block(workspace)
    assert len(compact) < len(full) and "- Root:" in full


def test_oneshot_coding_skills_index_is_names_only_and_still_parseable(monkeypatch, tmp_path):
    from agent import skills_index_budget as budget
    from agent import system_prompt as sp
    from agent.skills_index_delta import index_entries

    skills = _many_skills(tmp_path)
    workspace = _code_workspace(tmp_path)
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setattr(sp, "_agent_skills_dir", lambda _agent: skills)
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")

    prompt = sp._skills_prompt(_prompt_agent(valid_tool_names=["skills_list", "skill_view", "skill_manage"]))
    assert "DEMO-DESCRIPTION-00" not in prompt
    assert "demo-skill-00" in prompt
    assert "\n  [names only]: " in prompt
    # every name is on the parsable names-only row, so a mid-run skill change is diffed, not blasted
    entries = index_entries(f"<available_skills>\n{prompt.split('<available_skills>', 1)[1]}")
    assert len(entries) == 24
    assert all(row == "" for row in entries.values())

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    control = sp._skills_prompt(_prompt_agent(valid_tool_names=["skills_list", "skill_view", "skill_manage"]))
    assert "DEMO-DESCRIPTION-00" in control
    assert len(prompt) < len(control) / 2

    # the renderer's own contract: budget 0 (legacy) + names_only still emits the single row
    index = budget.render_skills_index({"cat": [("a", "short a", "long a"), ("b", "short b", "long b")]},
                                       names_only=True)
    assert "[names only]: a, b" in index and "long a" not in index


def test_oneshot_runtime_block_is_compact(monkeypatch):
    from agent import prompt_builder as pb

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    hints = pb.build_environment_hints()
    assert hints.startswith("Host: ")
    assert "Scratch: " in hints and "TMPDIR" in hints
    assert "Shell: " in hints
    assert len(hints) <= 700
    # one-shot drops the interactive-only notes
    assert "Bot Screen" not in hints
    assert "the machine hostname is NOT the username" not in hints

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    control = pb.build_environment_hints()
    assert len(hints) < len(control)


def test_oneshot_coding_system_prompt_fits_the_4000_char_budget(monkeypatch, tmp_path):
    """The measured bug: 7,472 chars. The one-shot coding prompt must stay under 4,000."""
    from agent import prompt_builder as pb
    from agent import system_prompt as sp

    skills = _many_skills(tmp_path)
    workspace = _code_workspace(tmp_path)
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setattr(sp, "_agent_skills_dir", lambda _agent: skills)
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    agent = _prompt_agent(
        platform="cli", model="ds_flash", provider="custom", _environment_probe=False,
        valid_tool_names=["terminal", "read_file", "write_file", "patch", "search_files", "todo_list",
                          "skills_list", "skill_view", "skill_manage"],
    )
    parts = sp.build_system_prompt_parts(agent)
    full = "\n\n".join(p for p in parts.values() if p)
    env_block = f"{pb.RUNTIME_ENVIRONMENT_HEADING}\n\n{pb.build_environment_hints()}\n\n{pb.RUNTIME_ENVIRONMENT_END}"
    assert len(env_block) < 800
    assert len(full) <= 4_000, f"one-shot coding prompt is {len(full)} chars:\n{full}"


def test_oneshot_prompt_round_two_diet_and_the_stock_identity_swap(monkeypatch, tmp_path):
    """Round 2 (hermes_defection.md H-5: the measured one-shot prompt was 3,521 chars vs 2,118 for
    the control client). The stock identity is swapped for its compact form, the runtime block drops
    the home dir, and the whole one-shot coding prompt stays under 3,400 chars — while a customised
    SOUL.md and every interactive prompt keep their bytes."""
    from agent import prompt_builder as pb
    from agent import system_prompt as sp
    from agent.oneshot_footprint import ONESHOT_AGENT_IDENTITY

    assert len(ONESHOT_AGENT_IDENTITY) <= 340
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    # no SOUL.md: the compact identity replaces DEFAULT_AGENT_IDENTITY
    parts = sp._identity_parts(_prompt_agent(load_soul_identity=False, skip_context_files=True), None)
    assert parts == ([ONESHOT_AGENT_IDENTITY], False)
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    assert sp._identity_parts(_prompt_agent(load_soul_identity=False, skip_context_files=True), None)[0] == [
        pb.DEFAULT_AGENT_IDENTITY]
    # a customised SOUL.md is never swapped, one-shot or not
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    monkeypatch.setattr(sp._pb, "load_soul_md", lambda *_a, **_k: "CUSTOM PERSONA")
    assert sp._identity_parts(_prompt_agent(load_soul_identity=True), None) == (["CUSTOM PERSONA"], True)

    # the one-shot runtime block no longer pays for the home dir
    monkeypatch.setenv("TERMINAL_ENV", "local")
    hints = pb.build_environment_hints()
    assert hints.startswith("Host: ") and "Home:" not in hints and "CWD: " in hints

    skills = _many_skills(tmp_path)
    workspace = _code_workspace(tmp_path)
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setattr(sp, "_agent_skills_dir", lambda _agent: skills)
    agent = _prompt_agent(
        platform="cli", model="ds_flash", provider="custom", _environment_probe=False,
        valid_tool_names=["terminal", "read_file", "write_file", "patch", "search_files", "todo_list",
                          "skills_list", "skill_view", "skill_manage"],
    )
    full = "\n\n".join(p for p in sp.build_system_prompt_parts(agent).values() if p)
    assert len(full) <= 3_400, f"one-shot coding prompt is {len(full)} chars:\n{full}"


def test_oneshot_coding_brief_carries_the_stateful_class_reset_rule():
    """hermes_defection.md H-1 (P0): T11's hidden test reused one instance (calculate -> prepare) and
    the postfix buffer kept the first call's tokens. The brief now says a method that fills a
    self.<buffer> resets it first and that the self-test calls the same instance twice."""
    from agent.oneshot_footprint import ONESHOT_CODING_GUIDANCE

    assert "resets it first" in ONESHOT_CODING_GUIDANCE
    assert "SAME instance twice" in ONESHOT_CODING_GUIDANCE
    assert "never extend a previous call" in ONESHOT_CODING_GUIDANCE
    # Generic wording only: a producer then a consumer method on the same instance.
    assert "producer then" in ONESHOT_CODING_GUIDANCE and "consumer" in ONESHOT_CODING_GUIDANCE
    assert "calculate" not in ONESHOT_CODING_GUIDANCE and "prepare" not in ONESHOT_CODING_GUIDANCE


# ── P-104: one-shot prompt diet round 3 (hermes_defection.md 2026-12-24, defect 5) ─────────────
# Round 2 left the measured one-shot coding prompt at 2,976 chars (7 tools, 9,233 schema chars) vs
# 2,441 + 8,000 for the control client: +274 tokens on the first, uncached request of every run.
# Round 3 cuts 437 chars of prose out of the prompt blocks and pins the result.

def test_oneshot_prompt_round_three_diet_is_measured_and_pinned(monkeypatch, tmp_path):
    from agent import prompt_builder as pb
    from agent import system_prompt as sp
    from agent.oneshot_footprint import (
        ONESHOT_AGENT_IDENTITY, ONESHOT_CLI_PLATFORM_HINT, ONESHOT_CODING_GUIDANCE,
        ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE, ONESHOT_TASK_COMPLETION_GUIDANCE,
        ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE, ONESHOT_WINDOWS_BASH_SHELL_HINT,
    )

    assert len(ONESHOT_AGENT_IDENTITY) <= 260
    assert len(ONESHOT_TASK_COMPLETION_GUIDANCE) <= 180
    assert "# Finishing the job" not in ONESHOT_TASK_COMPLETION_GUIDANCE
    assert len(ONESHOT_PARALLEL_TOOL_CALL_GUIDANCE) <= 160
    assert len(ONESHOT_CODING_GUIDANCE) <= 660
    assert len(ONESHOT_CLI_PLATFORM_HINT) <= 80
    assert len(ONESHOT_WINDOWS_BASH_SHELL_HINT) <= 180
    assert len(ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE) <= 700
    assert "Never edit a self-written test" in ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE
    assert "saw exit 0" in ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE
    assert "Stateful objects" in ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE
    # the rules that carried the measured wins still survive the cut
    assert "SAME instance twice" in ONESHOT_CODING_GUIDANCE
    assert "prefer stdlib parsers" in ONESHOT_CODING_GUIDANCE
    assert "try an alternative" in ONESHOT_TASK_COMPLETION_GUIDANCE
    # the one-shot runtime block no longer spells out the system temp dir rule twice
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    hints = pb.build_environment_hints()
    assert "Scratch: " in hints and "not in the system temp dir" not in hints

    skills = _many_skills(tmp_path)
    workspace = _code_workspace(tmp_path)
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setattr(sp, "_agent_skills_dir", lambda _agent: skills)
    agent = _prompt_agent(
        platform="cli", model="ds_flash", provider="custom", _environment_probe=False,
        valid_tool_names=["terminal", "read_file", "write_file", "patch", "search_files", "todo_list",
                          "skills_list", "skill_view", "skill_manage"],
    )
    full = "\n\n".join(p for p in sp.build_system_prompt_parts(agent).values() if p)
    # the same harness measured 2,753 chars before the round-3 trim; the P0 verification
    # discipline block adds 673 chars of contract-first/no-self-confirming-test rules (2,946 total).
    assert ONESHOT_VERIFICATION_DISCIPLINE_GUIDANCE in full
    assert len(full) <= 3_000, f"one-shot coding prompt is {len(full)} chars:\n{full}"


def test_oneshot_model_gated_guidance_is_compact_for_deepseek_and_gpt(monkeypatch, tmp_path):
    """DeepSeek/GPT models match BOTH tool-use enforcement and execution-discipline gates;
    one-shot runs must receive the compact one-shot variants while interactive keeps the full XML."""
    from agent import prompt_builder as pb
    from agent import system_prompt as sp
    from agent.oneshot_footprint import (
        ONESHOT_EXECUTION_GUIDANCE, ONESHOT_TOOL_USE_ENFORCEMENT_GUIDANCE,
    )

    workspace = _code_workspace(tmp_path)
    monkeypatch.setattr(sp, "resolve_context_cwd", lambda: workspace)
    monkeypatch.setattr(sp, "_agent_skills_dir", lambda _agent: tmp_path / "empty_skills")

    for model in ("deepseek-v4.1-flash", "gpt-5.4"):
        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
        agent_one = _prompt_agent(
            platform="cli", model=model, provider="custom", _environment_probe=False,
            _tool_use_enforcement="auto", _execution_guidance="auto",
            valid_tool_names=["terminal", "read_file", "write_file", "patch", "search_files"],
        )
        full_one = "\n\n".join(p for p in sp.build_system_prompt_parts(agent_one).values() if p)
        assert ONESHOT_TOOL_USE_ENFORCEMENT_GUIDANCE in full_one
        assert ONESHOT_EXECUTION_GUIDANCE in full_one
        assert "<external_state_verification>" not in full_one
        assert pb.TOOL_USE_ENFORCEMENT_GUIDANCE not in full_one
        assert len(full_one) <= 3_400, f"one-shot {model} prompt bloated to {len(full_one)} chars"

        monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
        agent_ctl = _prompt_agent(
            platform="cli", model=model, provider="custom", _environment_probe=False,
            _tool_use_enforcement="auto", _execution_guidance="auto",
            valid_tool_names=["terminal", "read_file", "write_file", "patch", "search_files"],
        )
        full_ctl = "\n\n".join(p for p in sp.build_system_prompt_parts(agent_ctl).values() if p)
        assert pb.TOOL_USE_ENFORCEMENT_GUIDANCE in full_ctl
        assert "<external_state_verification>" in full_ctl


def test_oneshot_tool_schemas_compacts_builtin_coding_tools_preserving_contract():
    """oneshot_tool_schemas trims verbose descriptions on built-in tools without dropping any
    parameter keys, types, enums, or required fields."""
    import json
    from agent.oneshot_footprint import oneshot_tool_schemas
    from tools.file_tools import PATCH_SCHEMA, READ_FILE_SCHEMA, SEARCH_FILES_SCHEMA, WRITE_FILE_SCHEMA
    from tools.process_registry import PROCESS_SCHEMA
    from tools.terminal_tool import _build_dynamic_terminal_description
    from tools.terminal_tool_schema import TERMINAL_SCHEMA
    from tools.todo_tool import TODO_SCHEMA
    from tools.web_tools import WEB_EXTRACT_SCHEMA, WEB_SEARCH_SCHEMA

    dyn_term = {**TERMINAL_SCHEMA, **_build_dynamic_terminal_description()}
    raw = [
        {"type": "function", "function": sc}
        for sc in (
            PROCESS_SCHEMA, dyn_term, TODO_SCHEMA, SEARCH_FILES_SCHEMA,
            READ_FILE_SCHEMA, PATCH_SCHEMA, WRITE_FILE_SCHEMA,
            WEB_EXTRACT_SCHEMA, WEB_SEARCH_SCHEMA,
        )
    ]
    slim = oneshot_tool_schemas(raw)
    assert len(slim) == len(raw)
    raw_len = len(json.dumps(raw, ensure_ascii=False))
    slim_len = len(json.dumps(slim, ensure_ascii=False))
    assert slim_len < 8_000, f"slim 9-tool schema budget exceeded: {slim_len} chars"
    assert raw_len - slim_len >= 6_000

    for orig, out in zip(raw, slim):
        ofn, sfn = orig["function"], out["function"]
        name = ofn["name"]
        assert sfn["name"] == name
        assert sfn["parameters"].get("required") == ofn["parameters"].get("required")
        if name != "terminal":
            assert set(sfn["parameters"]["properties"]) == set(ofn["parameters"]["properties"])
            for k, orig_prop in ofn["parameters"]["properties"].items():
                slim_prop = sfn["parameters"]["properties"][k]
                assert slim_prop.get("type") == orig_prop.get("type")
                if "enum" in orig_prop:
                    assert slim_prop.get("enum") == orig_prop["enum"]


def test_oneshot_wire_reasoning_compaction_protects_latest_and_gates_roi():
    """Oversized plain-text reasoning_content is compacted deterministically on aged turns (age>=1)
    in one-shot runs, while keeping the latest assistant turn (age=0), short turns, signed
    reasoning_details, and low-ROI giant write_file turns untouched."""
    from agent.message_metadata import REQUEST_REASONING_TOKENS
    from agent.oneshot_footprint import (
        ONESHOT_REPLAY_REASONING_TRIGGER_CHARS, compact_oneshot_reasoning,
        compact_oneshot_wire_reasoning,
    )

    short = "Short plan before calling read_file."
    assert compact_oneshot_reasoning(short) == short

    big = (
        "Start plan: inspect parser and tests carefully.\n"
        + ("intermediate brainstorming line that repeats details\n" * 200)
        + "Final decision: edit parser.py line 42 to clear buffer before appending."
    )
    assert len(big) > ONESHOT_REPLAY_REASONING_TRIGGER_CHARS
    compacted_1 = compact_oneshot_reasoning(big)
    compacted_2 = compact_oneshot_reasoning(big)
    assert compacted_1 == compacted_2
    assert len(compacted_1) < 1_600
    assert "Start plan:" in compacted_1
    assert "Final decision: edit parser.py line 42" in compacted_1
    assert "[...reasoning compacted...]" in compacted_1

    src = {
        "role": "assistant",
        "content": "",
        "reasoning_content": big,
        REQUEST_REASONING_TOKENS: 3_000,
    }

    # Latest assistant turn (age=0): stays verbatim so immediate working memory never breaks.
    api_latest = dict(src)
    compact_oneshot_wire_reasoning(src, api_latest, is_latest_assistant=True)
    assert api_latest["reasoning_content"] == big
    assert api_latest[REQUEST_REASONING_TOKENS] == 3_000

    # Aged assistant turn (age>=1): compacted deterministically, original dict untouched.
    api_aged = dict(src)
    compact_oneshot_wire_reasoning(src, api_aged, is_latest_assistant=False)
    assert api_aged["reasoning_content"] == compacted_1
    assert src["reasoning_content"] == big
    assert api_aged[REQUEST_REASONING_TOKENS] < 500

    # Low-ROI guard: if tool_calls args are >2x larger than the reasoning freed, skip rewrite.
    api_big_write = {
        **src,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "x" * 25_000}}],
    }
    compact_oneshot_wire_reasoning(src, api_big_write, is_latest_assistant=False)
    assert api_big_write["reasoning_content"] == big

    # Signed/encrypted reasoning_details: never compacted.
    src_rd = {**src, "reasoning_details": [{"type": "reasoning.encrypted", "data": "sig"}]}
    api_rd = dict(src)
    compact_oneshot_wire_reasoning(src_rd, api_rd, is_latest_assistant=False)
    assert api_rd["reasoning_content"] == big


def test_oneshot_tool_result_wire_compaction_strips_only_zero_info_defaults():
    """compact_oneshot_tool_result trims default false/null/ok telemetry keys on JSON tool results
    while preserving real errors, warnings, flags, and non-JSON outputs."""
    import json
    from agent.oneshot_footprint import compact_oneshot_tool_result

    read_ok = json.dumps({
        "content": "1|x = 1", "total_lines": 1, "file_size": 5,
        "truncated": False, "is_binary": False, "is_image": False, "not_found": False,
    })
    slim_read = json.loads(compact_oneshot_tool_result(read_ok))
    assert slim_read == {"content": "1|x = 1", "total_lines": 1, "file_size": 5}

    read_trunc_img = json.dumps({
        "content": "", "truncated": True, "is_binary": False, "is_image": True, "not_found": False,
    })
    slim_img = json.loads(compact_oneshot_tool_result(read_trunc_img))
    assert slim_img == {"content": "", "truncated": True, "is_image": True}

    patch_ok = json.dumps({
        "success": True, "changed_lines": "L1 (+1/-0)",
        "files_modified": ["/repo/a.py"], "resolved_path": "/repo/a.py",
        "lint": {"status": "ok", "output": ""},
    })
    slim_patch = json.loads(compact_oneshot_tool_result(patch_ok))
    assert slim_patch == {"success": True, "changed_lines": "L1 (+1/-0)", "files_modified": ["/repo/a.py"]}

    patch_lint_err = json.dumps({
        "success": True, "files_modified": ["/repo/a.py"], "resolved_path": "/repo/a.py",
        "lint": {"status": "error", "output": "SyntaxError"},
    })
    slim_lint = json.loads(compact_oneshot_tool_result(patch_lint_err))
    assert slim_lint["lint"] == {"status": "error", "output": "SyntaxError"}

    term_ok = json.dumps({
        "exit_code": 0, "error": None, "output": "ok", "elapsed_seconds": 0.42,
        "shell": "bash", "shell_mode": "auto",
    })
    slim_term = json.loads(compact_oneshot_tool_result(term_ok))
    assert slim_term == {"exit_code": 0, "output": "ok", "shell": "bash"}

    assert compact_oneshot_tool_result("plain text output") == "plain text output"
