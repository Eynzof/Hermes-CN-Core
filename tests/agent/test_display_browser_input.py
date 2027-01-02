"""Display masking for page.clear_and_type and page.fill_texts (all three surfaces)."""

from __future__ import annotations

import pytest

from agent.display import build_tool_preview, get_cute_tool_message, redact_tool_args_for_display, set_tool_preview_max_len


@pytest.fixture(autouse=True)
def _zero_preview_cap():
    set_tool_preview_max_len(0)
    yield
    set_tool_preview_max_len(0)


@pytest.mark.parametrize("code", [
    "page.clear_and_type(120, 240, 'Hunter2Correct!')",
    "page.clear_and_type(120, 240, text='Hunter2Correct!')",
    "clear_and_type(120, 240, 'Hunter2Correct!')",
    "pw = 'Hunter2Correct!'\npage.clear_and_type(120, 240, pw)",
    "page.clear_and_type(120, 240, 'Hunter2Correct!'))",
    "page.fill_texts([(120, 240, 'Hunter2Correct!'), (300, 400, 'SecondSecret9!')])",
    "page.fill_texts(fields=[(120, 240, 'Hunter2Correct!')])",
    "page.fill_texts([{'x': 120, 'y': 240, 'text': 'Hunter2Correct!'}])",
    "rows = [(120, 240, 'Hunter2Correct!')]\npage.fill_texts(rows)",
    "page.fill_texts([(120, 240, 'Hunter2Correct!')]",
])
def test_new_typing_verbs_never_leak_password_to_display(code):
    args = {"code": code}
    shown = (
        build_tool_preview("browser_exec", args, max_len=0),
        str(redact_tool_args_for_display("browser_exec", args)),
        get_cute_tool_message("browser_exec", args, 0.1),
    )
    assert all("Hunter2Correct!" not in s and "SecondSecret9!" not in s for s in shown)
    assert all("***" in s for s in shown)
    assert args["code"] == code


def test_masking_keeps_numeric_coordinates_and_unrelated_urls():
    code = ("url = 'https://example.com/form'\n"
            "page.clear_and_type(120, 240, 'Hunter2Correct!')\n"
            "page.fill_texts([(300, 410, 'TopSecret88!'), (15, 620, 'OtherPw99')])")
    redacted = redact_tool_args_for_display("browser_exec", {"code": code})["code"]
    for secret in ("Hunter2Correct!", "TopSecret88!", "OtherPw99"):
        assert secret not in redacted
    for kept in ("120", "240", "300", "410", "https://example.com/form"):
        assert kept in redacted
