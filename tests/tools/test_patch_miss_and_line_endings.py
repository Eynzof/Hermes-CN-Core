"""Multi-line vote / Dice miss hints, normalized already-applied check, mixed CRLF/LF edits."""

import json
from pathlib import Path

from tools.file_tools import patch_tool
from tools.fuzzy_match import find_closest_lines, format_no_match_hint, is_already_applied


def test_multiline_voting_aligns_generic_first_line_to_real_region():
    lines = ["def block_zero():"]
    for block in range(30):
        lines.append("try:")
        lines.append(f"    handle_step_a_{block}()")
        lines.append(f"    handle_step_b_{block}()")
    old = "try:\n    handle_step_a_17()\n    handle_step_b_17()\n    handle_step_c_wrong()\n"
    hint = find_closest_lines(old, "\n".join(lines) + "\n")
    assert "handle_step_a_17()" in hint and "handle_step_b_17()" in hint
    assert "handle_step_a_3()" not in hint or hint.index("handle_step_a_17()") < hint.index("handle_step_a_3()")


def test_multiline_voting_ignores_punctuation_only_lines_and_typographic_quotes():
    content = (
        "x = 1\n"
        "msg = “ready” — ok\n"
        "step_alpha()\n"
        "step_beta()\n"
        "step_gamma()\n"
    )
    old = '{\n    msg = "ready" - ok\n    step_alpha()\n    step_beta()\n    step_gamma_typo()\n'
    hint = find_closest_lines(old, content)
    assert "msg = " in hint and "step_beta()" in hint


def test_dice_bigram_finds_typo_without_first_line_exact_match():
    content = "def alpha():\n    pass\n\ndef compute_total(items):\n    return sum(items)\n"
    hint = find_closest_lines("def compute_totl(items):", content)
    assert "def compute_total(items):" in hint


def test_no_match_hint_keeps_marker_and_patch_error_carries_rich_hint(tmp_path):
    f = tmp_path / "mod.py"
    lines = ["def start():"] + [f"    row_{i} = compute_{i}()" for i in range(60)]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    old = "row_30 = compute_30()\nrow_31 = compute_31()\nrow_32 = compute_32_WRONG()\n"
    raw = patch_tool(path=str(f), old_string=old, new_string="row_30 = compute_30()\nrow_31 = compute_31()\nrow_32 = fixed()\n", task_id="miss-hint-test")
    result = json.loads(raw)
    assert result.get("error") and "Could not find" in result["error"]
    assert "Did you mean one of these sections?" in result["error"]
    assert "row_31 = compute_31()" in result["error"]


def test_is_already_applied_typographic_normalization_keeps_whitespace_strict():
    assert is_already_applied('result = “ok”\n', 'result = “yes”', 'result = "ok"') is True
    # Whitespace still differs: never auto-succeeds (safety contract).
    assert is_already_applied("def new_name( x ):\n", "def old_name(x):", "def new_name(x):") is False


def test_patch_mixed_crlf_and_lf_preserves_untouched_line_endings(tmp_path):
    target = tmp_path / "mixed.txt"
    original = b"a\r\nb\r\nc\r\nd\r\nkeep_lf_1\nkey = 1\nkeep_lf_2\n"
    target.write_bytes(original)
    raw = patch_tool(path=str(target), old_string="key = 1", new_string="key = 2\nadded = 3", task_id="crlf-mixed-test")
    res = json.loads(raw)
    assert res.get("success") is True, res
    data = target.read_bytes()
    assert data.startswith(b"a\r\nb\r\nc\r\nd\r\nkeep_lf_1\n"), data
    assert data.endswith(b"keep_lf_2\n"), data
    assert b"key = 2" in data and b"added = 3" in data
