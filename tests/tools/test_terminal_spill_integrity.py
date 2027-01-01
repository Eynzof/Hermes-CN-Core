"""Spillover envelopes for terminal results keep exit_code and the command's tail."""

import json
from pathlib import Path

from tools.budget_config import BudgetConfig, budget_for_context_window
from tools.tool_output_bound import bound_tool_output


def _envelope_sections(text: str) -> tuple[str, str]:
    head_part = text.split("--- head (first ", 1)[1].split(") ---\n", 1)[1].split("\n--- tail", 1)[0]
    tail_part = text.split("--- tail (last ", 1)[1].split(") ---\n", 1)[1].split("\n--- ", 1)[0]
    return head_part, tail_part


def _big_pytest_json() -> str:
    lines = [f"tests/test_mod.py::test_case_{i} PASSED" for i in range(2500)]
    lines.append("FAILED tests/test_contract.py::test_edge - AssertionError: requirement mismatch")
    lines.append("1 failed, 2499 passed in 12.34s")
    return json.dumps(
        {
            "output": "\n".join(lines),
            "exit_code": 1,
            "error": None,
            "verification_evidence": {"status": "failed", "kind": "pytest", "scope": "focused", "canonical_command": "pytest -q"},
        },
        ensure_ascii=False,
    )


def test_terminal_spill_header_and_previews_preserve_exit_code_and_output_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    content = _big_pytest_json()
    cfg = BudgetConfig(result_tokens=500, preview_head_tokens=500, preview_tail_tokens=300)
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-spill-json", config=cfg)
    assert res.truncated is True
    header_line = res.text.splitlines()[1]
    assert "exit_code=1" in header_line
    head_part, tail_part = _envelope_sections(res.text)
    assert "exit_code" in head_part
    assert "FAILED tests/test_contract.py::test_edge" in tail_part
    assert "1 failed, 2499 passed in 12.34s" in tail_part
    assert "verification_evidence" not in tail_part
    assert not tail_part.rstrip().endswith("}")


def test_30kb_spill_with_verification_reminder_still_shows_exit_and_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    lines = [f"collected test line {i} ...................... PASSED" for i in range(700)]
    lines.append("FAILED tests/test_t40.py::test_hidden_contract - AssertionError: expected X got Y")
    lines.append("=== 1 failed, 699 passed in 8.90s ===")
    content = json.dumps({
        "exit_code": 1, "error": None, "output": "\n".join(lines),
        "_verification_reminder": "double-check the requirement before editing tests",
    }, ensure_ascii=False)
    assert 28_000 < len(content) < 40_000
    cfg = BudgetConfig(result_tokens=2000, preview_head_tokens=500, preview_tail_tokens=300)
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-30k-reminder", config=cfg)
    assert res.truncated is True and "<persisted-output>" in res.text
    assert "exit_code=1" in res.text.splitlines()[1]
    head_part, tail_part = _envelope_sections(res.text)
    assert "exit_code" in head_part
    assert "AssertionError: expected X got Y" in tail_part and "1 failed, 699 passed" in tail_part
    assert "_verification_reminder" not in tail_part and "double-check the requirement" not in tail_part


def test_terminal_spill_ignores_trailing_non_json_notice_in_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    content = _big_pytest_json() + "\n\n[Tool loop warning: repeated_call; count=3; stop repeating]"
    cfg = BudgetConfig(result_tokens=500, preview_head_tokens=500, preview_tail_tokens=300)
    res = bound_tool_output(content, tool_name="terminal", tool_use_id="t-spill-trailing", config=cfg)
    assert res.truncated is True
    _head, tail_part = _envelope_sections(res.text)
    assert "1 failed, 2499 passed in 12.34s" in tail_part
    assert "Tool loop warning" not in tail_part
    assert "exit_code=1" in res.text.splitlines()[1]


def test_terminal_spill_reuses_existing_full_output_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    archive = tmp_path / "capture-full.txt"
    archive.write_text("FULL ORIGINAL COMMAND OUTPUT\n" * 5000, encoding="utf-8")
    payload = {
        "output": "tail preview line\n" * 2000,
        "exit_code": 1,
        "error": None,
        "output_total_chars": 140000,
        "full_output_path": str(archive),
    }
    cfg = BudgetConfig(result_tokens=500, preview_head_tokens=500, preview_tail_tokens=300)
    res = bound_tool_output(json.dumps(payload), tool_name="terminal", tool_use_id="t-leaf", config=cfg)
    assert res.truncated is True
    assert res.spill_path == str(archive)
    assert f"Full output saved to: {archive}" in res.text
    assert archive.read_text(encoding="utf-8").startswith("FULL ORIGINAL COMMAND OUTPUT")


def test_terminal_result_json_places_exit_code_before_output(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    from tools.terminal_tool_result import finalize_foreground_result

    out = finalize_foreground_result(
        command="pytest -q",
        result={"output": "FAILED tests/test_a.py::test_x\n" * 200, "returncode": 1},
        env=None,
        env_type="local",
        effective_task_id="default",
        task_id="default",
        session_id="s1",
        session_key="s1",
        workdir=str(tmp_path),
        command_cwd=str(tmp_path),
        approval_note=None,
    )
    data = json.loads(out)
    assert data["exit_code"] == 1
    assert out.index('"exit_code"') < out.index('"output"')


def test_large_window_budget_scales_caps_and_explicit_config_wins(tmp_path, monkeypatch):
    large = budget_for_context_window(1_000_000)
    assert large.result_tokens == 8_000
    assert large.turn_tokens == 24_000
    small = budget_for_context_window(32_000)
    assert (small.result_tokens, small.turn_tokens) == (1_000, 4_000)

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("token_budget:\n  result_tokens: 1234\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    from agent.token_budget import load_token_budget
    cfg = load_token_budget(1_000_000)
    assert cfg.result_tokens == 1234
