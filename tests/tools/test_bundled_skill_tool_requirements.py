"""Skills that only work with a gated toolset hide when it is unavailable.

The skills index promised `dogfood` (browser) and `computer-use` while the
registry reported both toolsets unavailable every turn, so a model loaded
the skill and then had no tools to follow it with.
"""

from pathlib import Path

import pytest

from agent.prompt_builder import _skill_should_show
from agent.skill_utils import extract_skill_conditions, parse_frontmatter

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("skill", "toolset"),
    [
        ("software-development/dogfood", "browser"),
        ("autonomous-ai-agents/computer-use", "computer_use"),
    ],
)
def test_skill_requires_its_toolset(skill, toolset):
    frontmatter, _ = parse_frontmatter((ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8"))
    conditions = extract_skill_conditions(frontmatter)
    assert conditions["requires_toolsets"] == [toolset]
    assert _skill_should_show(conditions, {"terminal"}, {"terminal", "file"}) is False
    assert _skill_should_show(conditions, {"terminal"}, {"terminal", toolset}) is True
