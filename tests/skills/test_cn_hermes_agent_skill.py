"""[CN-fork] P-108: the bundled hermes-agent skill describes the CN desktop."""

from pathlib import Path

import hermes_yaml as yaml

SKILL = Path(__file__).resolve().parents[2] / "skills" / "autonomous-ai-agents" / "hermes-agent" / "SKILL.md"


def _text():
    return SKILL.read_text(encoding="utf-8")


def test_frontmatter_still_parses():
    text = _text()
    assert text.startswith("---")
    meta = yaml.safe_load(text.split("---", 2)[1])
    assert meta["name"] == "hermes-agent"


def test_cn_desktop_section_before_hub_body():
    text = _text()
    cn = text.index("在 Hermes 中文社区桌面版里运行时")
    assert cn < text.index("**This skill is a hub.**")
    section = text[cn:text.index("**This skill is a hub.**")]
    for fact in ("cn.org.hermesagent.desktop", "Tauri", "desktop-ui.sqlite", "desktop-bin", "$HERMES_HOME", "current.json"):
        assert fact in section, fact


def test_surfaces_line_no_longer_claims_only_electron():
    assert "a native Electron desktop app, a web dashboard" not in _text()
