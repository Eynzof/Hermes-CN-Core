"""[CN-fork] P-207: built-in dsh and gemini-cli delegation skills."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent.skill_utils import SKILL_PROMPT_DESC_LIMIT, parse_frontmatter, skill_matches_platform
from tools import skills_sync

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = REPO_ROOT / "skills" / "autonomous-ai-agents"

PRIVATE_OR_LOCAL_PATTERNS = (
    re.compile(r"/Users/[a-zA-Z0-9._-]+/"),
    re.compile(r"/home/(?!runner\b)[a-zA-Z0-9._-]+/"),
    re.compile(r"[A-Z]:\\+Users\\+(?!<)"),
    re.compile(r"\brea-agents\b", re.IGNORECASE),
    re.compile(r"\bcordis\.patch\.yml\b", re.IGNORECASE),
)


@pytest.mark.parametrize("skill_name", ["dsh", "gemini-cli"])
def test_builtin_coding_agent_skill_frontmatter_and_privacy(skill_name: str):
    skill_md = SKILLS_ROOT / skill_name / "SKILL.md"
    assert skill_md.is_file(), f"missing bundled skill: {skill_md}"
    raw = skill_md.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)

    assert meta["name"] == skill_name
    desc = str(meta.get("description") or "")
    assert 0 < len(desc) <= SKILL_PROMPT_DESC_LIMIT
    assert desc.endswith(".")
    assert set(meta["platforms"]) >= {"linux", "macos", "windows"}
    assert skill_matches_platform(meta)
    assert meta.get("metadata", {}).get("hermes", {}).get("tags")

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


def test_dsh_skill_documents_verified_cli_flags_and_boundaries():
    _, body = parse_frontmatter((SKILLS_ROOT / "dsh" / "SKILL.md").read_text(encoding="utf-8"))
    for token in (
        "dsh headless",
        "--json",
        "--session-id",
        "--permission-mode",
        "--approval-policy",
        "--add-dir",
        "workspace-write",
        "danger-full-access",
        "$DSH_HOME",
        "DEEPSEEK_API_KEY",
    ):
        assert token in body, f"dsh skill missing verified CLI token: {token}"


def test_gemini_cli_skill_documents_verified_cli_flags_and_boundaries():
    _, body = parse_frontmatter((SKILLS_ROOT / "gemini-cli" / "SKILL.md").read_text(encoding="utf-8"))
    for token in (
        "-p",
        "--prompt",
        "--model",
        "--approval-mode",
        "--yolo",
        "-o json",
        "stream-json",
        "--include-directories",
        "--resume",
        "--sandbox",
        "GEMINI_API_KEY",
        "GEMINI.md",
    ):
        assert token in body, f"gemini-cli skill missing verified CLI token: {token}"


def test_sync_skills_installs_dsh_and_gemini_cli_for_desktop_lookup(tmp_path, monkeypatch):
    """Desktop's Coding Agents page looks up skills by exact names `dsh` and `gemini-cli`."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_SKILLS", str(REPO_ROOT / "skills"))

    result = skills_sync.sync_skills(quiet=True)
    assert "dsh" in result["copied"]
    assert "gemini-cli" in result["copied"]
    assert (home / "skills" / "autonomous-ai-agents" / "dsh" / "SKILL.md").is_file()
    assert (home / "skills" / "autonomous-ai-agents" / "gemini-cli" / "SKILL.md").is_file()

    # Re-sync is idempotent and records both skills in .bundled_manifest.
    manifest = (home / "skills" / ".bundled_manifest").read_text(encoding="utf-8")
    assert "dsh:" in manifest
    assert "gemini-cli:" in manifest
