"""H360: official optional CLI coding-agent delegation skills contract tests."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent.skill_utils import SKILL_PROMPT_DESC_LIMIT, parse_frontmatter, skill_matches_platform
from tools.skill_linter import lint_skill
from tools.skills_guard import scan_skill, should_allow_install
from tools.skills_hub_official import OptionalSkillSource

REPO_ROOT = Path(__file__).resolve().parents[2]
OPTIONAL_SKILLS_ROOT = REPO_ROOT / "optional-skills" / "autonomous-ai-agents"

NEW_CODING_AGENT_SKILLS = (
    "pi",
    "zcode",
    "qwen-code",
    "kimi-code",
    "qoder",
    "codebuddy",
    "traecli",
    "mcode",
    "cursor-agent",
)

REQUIRED_TOKENS: dict[str, tuple[str, ...]] = {
    "pi": (
        "pi -p",
        "--mode json",
        "--mode rpc --no-session",
        "--tools read,grep,find,ls",
        "@earendil-works/pi-coding-agent",
        "~/.pi/agent/",
    ),
    "zcode": (
        "zcode -p",
        "--json",
        "--cwd",
        "--mode plan",
        "--mode edit",
        "--mode yolo",
        "https://zcode.z.ai",
        "zai-org/ZCode",
        "~/.zcode/",
    ),
    "qwen-code": (
        "qwen -p",
        "--output-format stream-json",
        "--approval-mode plan",
        "--approval-mode auto-edit",
        "--approval-mode yolo",
        "@qwen-code/qwen-code",
        "~/.qwen/",
    ),
    "kimi-code": (
        "kimi -p",
        "--output-format stream-json",
        "--yolo",
        "MoonshotAI/kimi-code",
        "~/.kimi-code/",
        "KIMI_API_KEY",
    ),
    "qoder": (
        "qodercli -p",
        "--output-format stream-json",
        "--yolo",
        "QODER_PERSONAL_ACCESS_TOKEN",
        "~/.qoder/",
    ),
    "codebuddy": (
        "codebuddy -p",
        "--output-format stream-json",
        "-y",
        "@tencent-ai/codebuddy-code",
        "~/.codebuddy/",
    ),
    "traecli": (
        "traecli exec",
        "--json",
        "--sandbox workspace-write",
        "--profile",
        "traecli review --uncommitted",
        "~/.trae/cli/",
    ),
    "mcode": (
        "mcode exec",
        "--cwd",
        "--output-format stream-json",
        "--prompt-mode coding",
        "mmx",
        "~/.minimax/",
    ),
    "cursor-agent": (
        "cursor-agent -p",
        "--output-format json",
        "--force",
        "CURSOR_API_KEY",
        "agent --version",
    ),
}

PRIVATE_OR_LOCAL_PATTERNS = (
    re.compile(r"/Users/[a-zA-Z0-9._-]+/"),
    re.compile(r"/home/(?!runner\b)[a-zA-Z0-9._-]+/"),
    re.compile(r"[A-Z]:\\+Users\\+(?!<)"),
    re.compile(r"\brea-agents\b", re.IGNORECASE),
    re.compile(r"\bcordis\.patch\.yml\b", re.IGNORECASE),
)


@pytest.mark.parametrize("skill_name", NEW_CODING_AGENT_SKILLS)
def test_optional_coding_agent_skill_lint_frontmatter_and_sections(skill_name: str):
    skill_md = OPTIONAL_SKILLS_ROOT / skill_name / "SKILL.md"
    assert skill_md.is_file(), f"missing optional skill: {skill_md}"
    raw = skill_md.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)

    assert meta["name"] == skill_name
    assert meta["license"] == "MIT"
    desc = str(meta.get("description") or "")
    assert 0 < len(desc) <= SKILL_PROMPT_DESC_LIMIT
    assert desc.endswith(".")
    assert set(meta["platforms"]) >= {"linux", "macos", "windows"}
    assert skill_matches_platform(meta)
    assert meta.get("metadata", {}).get("hermes", {}).get("tags")
    assert lint_skill(skill_md) == []

    for pattern in PRIVATE_OR_LOCAL_PATTERNS:
        assert not pattern.search(raw), f"{skill_name} matched forbidden pattern {pattern.pattern}"

    for heading in (
        "## When to Use",
        "## Prerequisites",
        "## How to Run",
        "## Quick Reference",
        "## Procedure",
        "## Pitfalls",
        "## Verification",
    ):
        assert heading in body, f"{skill_name} missing section {heading}"

    for token in REQUIRED_TOKENS[skill_name]:
        assert token in body, f"{skill_name} missing verified CLI token: {token}"


@pytest.mark.parametrize("skill_name", NEW_CODING_AGENT_SKILLS)
def test_optional_coding_agent_skill_discovered_and_fetched_offline(skill_name: str, monkeypatch):
    """Desktop offline installer discovers & fetches each skill strictly offline via OptionalSkillSource."""
    monkeypatch.setenv("HERMES_OPTIONAL_SKILLS", str(REPO_ROOT / "optional-skills"))

    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("OptionalSkillSource must resolve repo optional skills strictly offline")

    monkeypatch.setattr(OptionalSkillSource, "_fetch_from_live_repo", _forbid_network)
    monkeypatch.setattr(OptionalSkillSource, "_fetch_from_upstream", _forbid_network)
    monkeypatch.setattr(OptionalSkillSource, "_get_github", _forbid_network)

    source = OptionalSkillSource()
    catalog = {m.identifier: m for m in source._scan_all()}
    identifier = f"official/autonomous-ai-agents/{skill_name}"

    assert identifier in catalog, f"OptionalSkillSource did not discover {identifier}"
    meta = catalog[identifier]
    assert meta.name == skill_name
    assert meta.source == "official"
    assert meta.trust_level == "builtin"

    bundle = source.fetch_local(identifier)
    assert bundle is not None
    assert bundle.name == skill_name
    assert bundle.identifier == identifier
    assert "SKILL.md" in bundle.files

    scan = scan_skill(OPTIONAL_SKILLS_ROOT / skill_name, source="official", trust_level="builtin")
    allowed, _reason = should_allow_install(scan, force=False)
    assert allowed
    assert scan.verdict == "safe", f"{skill_name} unexpected guard verdict: {scan.verdict} ({scan.findings})"
