"""Large MCP servers stay lazily loaded: one summary line, not every name."""

import pytest

from tools import tool_search_catalog as tool_search
from tools.deferral import ToolSearchConfig
from tools.tool_search_catalog import _group_topics, build_catalog_listing_with_form


@pytest.fixture(autouse=True)
def _mcp_sources(monkeypatch):
    # Group by the server segment of mcp__<server>__<tool>, like the registry
    # does for real MCP toolsets (mcp-<server>).
    monkeypatch.setattr(
        tool_search,
        "_classify_source",
        lambda name: ("mcp", "mcp-" + name.split("__")[1]) if "__" in name else ("other", ""),
    )


def _tool(name: str, desc: str = "Does a thing.") -> dict:
    return {"type": "function", "function": {"name": name, "description": desc}}


def _rea_like(n: int = 278) -> list:
    verbs = ["inspect", "annotate", "match", "trace", "compare"]
    nouns = ["native_function", "native_data_type", "address_context", "process_snapshot"]
    out = []
    for i in range(n):
        out.append(_tool(f"mcp__rea__{verbs[i % 5]}_{nouns[i % 4]}_{i}"))
    return out


def test_oversized_server_is_summarized_even_when_names_fit():
    deferrable = _rea_like() + [_tool("mcp__linear__create_issue"), _tool("mcp__linear__list_teams")]
    text, form = build_catalog_listing_with_form(
        deferrable, max_tokens=60000, max_tools_per_group=40
    )
    assert form == "mixed"
    assert "rea (278 tools — names not listed; covers: " in text
    assert "mcp__rea__inspect_native_function_0" not in text
    # The small co-attached server keeps its per-tool lines.
    assert "- mcp__linear__create_issue" in text
    assert len(text) < 1200


def test_summary_topics_are_common_words_without_the_server_name():
    names = [t["function"]["name"] for t in _rea_like(40)]
    topics = _group_topics(names, "rea")
    assert topics[:2] == ["native", "function"] or "native" in topics
    assert "rea" not in topics and "mcp" not in topics
    assert topics == _group_topics(list(reversed(names)), "rea")


def test_cap_zero_keeps_previous_behavior():
    deferrable = _rea_like(60)
    text, form = build_catalog_listing_with_form(deferrable, max_tokens=60000)
    assert form == "full"
    assert "mcp__rea__inspect_native_function_0" in text


def test_only_oversized_servers_gives_groups_form():
    text, form = build_catalog_listing_with_form(
        _rea_like(), max_tokens=60000, max_tools_per_group=40
    )
    assert form == "groups"
    assert text.count("\n") == 1


def test_config_default_and_clamp():
    assert ToolSearchConfig.from_raw({}).listing_max_tools_per_group == 40
    assert ToolSearchConfig.from_raw({"listing_max_tools_per_group": 0}).listing_max_tools_per_group == 0
    assert ToolSearchConfig.from_raw({"listing_max_tools_per_group": -5}).listing_max_tools_per_group == 0
    assert ToolSearchConfig.from_raw({"listing_max_tools_per_group": "x"}).listing_max_tools_per_group == 40
