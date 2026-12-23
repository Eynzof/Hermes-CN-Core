"""``agent.context_inventory``: the itemised window adds up, is cut from the prompt really sent, and masks secrets."""

import json
from types import SimpleNamespace

import pytest

from agent import context_inventory as inventory
from agent import system_prompt
from agent.context_breakdown import compute_session_context_breakdown
from agent.model_metadata import estimate_tokens_rough
from agent.prompt_builder import _render_skills_index

SECRET = "sk-ant-api03-" + "Zq7" * 24


def _tool(name, description="does a thing"):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object"}}}


def _store(memory="", user=""):
    from tools.memory_tool_store import MEMORY_BLOCK_HEADERS
    rule = "═" * 46
    blocks = {"memory": memory, "user": user}
    return SimpleNamespace(format_for_system_prompt=lambda kind: (
        f"{rule}\n{MEMORY_BLOCK_HEADERS[kind]} [1%]\n{rule}\n{blocks[kind]}" if blocks[kind] else None))


@pytest.fixture
def agent(monkeypatch, tmp_path):
    """A duck-typed agent whose prompt is rendered by the real ``build_system_prompt_parts``."""
    index = _render_skills_index({"office": [("pdf", "Read PDF files"), ("docx", "Write Word files")],
                                  "zeta": [("zeta", "Alone in its category")]}, None, None)
    project = tmp_path / "AGENTS.md"
    project.write_text("Always run the linter.\n" * 5, encoding="utf-8")
    monkeypatch.setattr(system_prompt, "_skills_prompt", lambda a: a.skills_index)
    monkeypatch.setattr(system_prompt, "_agent_home", lambda a: tmp_path / "home")
    monkeypatch.setattr(system_prompt, "_coding_parts", lambda a: (["Coding brief."], ["Workspace snapshot."], []))
    monkeypatch.setattr(system_prompt, "resolve_context_cwd", lambda **kw: tmp_path)
    monkeypatch.setattr("agent.runtime_cwd.resolve_context_cwd", lambda **kw: tmp_path)
    monkeypatch.setattr("tools.schemas.get_tool_definitions", lambda **kw: [
        _tool("read_file"), _tool("mcp_docs_search", "search " * 50)])
    (tmp_path / "home").mkdir()
    return SimpleNamespace(
        skills_index=index, model="m", provider="custom", platform="desktop", session_id="s", pass_session_id=False,
        tools=[_tool("read_file", "read " * 40), _tool("write_file"), _tool("tool_search")],
        valid_tool_names={"read_file", "write_file", "tool_search"}, enabled_toolsets=None, disabled_toolsets=None,
        load_soul_identity=False, skip_context_files=False, _tool_use_enforcement=False, _memory_manager=None,
        _memory_store=_store("Likes short answers.", "Name: Zhang"), _memory_enabled=True, _user_profile_enabled=True,
        _plugin_system_prompt_sections_snapshot=(), compression_enabled=True,
        context_compressor=SimpleNamespace(context_length=200_000, last_prompt_tokens=0, threshold_tokens=150_000,
                                           compression_count=0))


def _items(payload, group):
    return next(g for g in payload["groups"] if g["id"] == group)["items"]


def _sent_prompt(agent):
    parts = system_prompt.build_system_prompt_parts(agent)
    return "\n\n".join(p for p in parts.values() if p)


def test_every_piece_of_a_new_chats_prompt_has_an_owner(agent):
    payload = inventory.compute_context_inventory(agent, [])
    assert payload["status"] == "ready"
    assert {i["name"] for i in _items(payload, "skills")} == {"pdf", "docx", "zeta", ""}
    assert [i["category"] for i in _items(payload, "skills") if i["name"] == "pdf"] == ["office"]
    assert {i["kind"] for i in _items(payload, "memory")} == {"memory", "user", "project_file"}
    assert "prompt:other" not in {i["id"] for i in _items(payload, "system_prompt")}, inventory.agent_item_text(
        agent, "prompt:other")
    prompt_tokens = sum(g["tokens"] for g in payload["groups"] if g["id"] in ("system_prompt", "skills", "memory"))
    # Cutting rounds each piece up by under a token.
    assert abs(prompt_tokens - estimate_tokens_rough(_sent_prompt(agent))) <= 20
    assert payload["context_used"] == payload["estimated_total"]
    for group in payload["groups"]:
        assert group["tokens"] == sum(i["tokens"] for i in group["items"])
        assert [i["tokens"] for i in group["items"]] == sorted((i["tokens"] for i in group["items"]), reverse=True)


def test_a_running_chat_lists_the_prompt_it_sends_not_todays_config(agent):
    agent._cached_system_prompt = _sent_prompt(agent)
    agent.skills_index = ""  # every skill switched off since
    assert "pdf" in {i["name"] for i in _items(inventory.compute_context_inventory(agent, []), "skills")}
    agent._cached_system_prompt = None  # the next compaction rebuilds it
    assert _items(inventory.compute_context_inventory(agent, []), "skills") == []


def test_a_project_file_edited_after_the_chat_started_keeps_its_row(agent, tmp_path):
    agent._cached_system_prompt = _sent_prompt(agent)
    (tmp_path / "AGENTS.md").write_text("Rewritten.", encoding="utf-8")
    row = next(i for i in _items(inventory.compute_context_inventory(agent, []), "memory") if i["kind"] == "project_file")
    assert row["path"] == str(tmp_path / "AGENTS.md")
    assert "Always run the linter." in inventory.agent_item_text(agent, row["id"])["text"]


def test_deferred_tools_are_listed_outside_the_window(agent):
    payload = inventory.compute_context_inventory(agent, [])
    assert [t["name"] for row in payload["deferred"] for t in row["tools"]] == ["mcp_docs_search"]
    assert _items(payload, "mcp") == []
    assert "mcp_docs_search" in inventory.agent_item_text(agent, "deferred:tool:mcp_docs_search")["text"]
    assert inventory.agent_item_text(agent, "tool:mcp_docs_search") is None


def test_injected_text_is_returned_with_credentials_masked(agent):
    agent._memory_store = _store(f"My key is {SECRET}")
    shown = inventory.agent_item_text(agent, "memory")
    assert shown["masked"] and SECRET not in json.dumps(shown)
    assert "My key is" in shown["text"]
    assert inventory.agent_item_text(agent, "skill:pdf") == {
        "id": "skill:pdf", "text": "- pdf: Read PDF files", "masked": False}
    assert inventory.agent_item_text(agent, "skill:nope") is None


def test_conversation_is_split_by_origin_and_by_tool(agent):
    messages = [
        {"role": "user", "content": "hi " * 50},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "x" * 4000}]
    rows = _items(inventory.compute_context_inventory(agent, messages), "conversation")
    assert (rows[0]["kind"], rows[0]["name"], rows[0]["count"]) == ("tool_result", "read_file", 1)
    assert {r["kind"] for r in rows} == {"tool_result", "user", "assistant"}
    assert not any(r["has_text"] for r in rows)


def test_compression_reports_the_floor_of_a_small_window_and_the_last_run(agent):
    state = inventory.compute_context_inventory(agent, [])["compression"]
    assert state == {"enabled": True, "threshold_tokens": 150_000, "min_threshold_percent": 75, "count": 0, "last_at": None}
    agent.context_compressor.last_compacted_at = 1_700_000_000.5
    agent.context_compressor.context_length = 1_000_000
    state = inventory.compute_context_inventory(agent, [])["compression"]
    assert (state["min_threshold_percent"], state["last_at"]) == (0, 1_700_000_000.5)


def test_a_frozen_prompt_alone_still_yields_skills(agent):
    payload = inventory.stored_context_inventory(_sent_prompt(agent), agent.tools, [{"role": "user", "content": "hi"}])
    assert {"pdf", "docx", "zeta"} <= {i["name"] for i in _items(payload, "skills")}
    assert _items(payload, "tools")


def test_breakdown_finds_the_index_in_the_volatile_tier(agent):
    """The index moved to the volatile tier; the breakdown kept looking in stable and counted it as system prompt."""
    categories = {c["id"]: c["tokens"] for c in compute_session_context_breakdown(agent, [])["categories"]}
    assert categories["skills"] > 0
    agent.skills_index = ""
    without = {c["id"]: c["tokens"] for c in compute_session_context_breakdown(agent, [])["categories"]}
    assert "skills" not in without
