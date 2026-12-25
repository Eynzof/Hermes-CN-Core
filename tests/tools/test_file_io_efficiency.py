"""Behavior-contract tests for file tool I/O efficiency (P-161).

Covers:
- search_files context hard cap at 5 lines with _note guidance.
- read_file balanced defaults: 800 lines and 48,000 chars with next_offset continuation.
- patch compact mode (file_tools.patch_diff_mode: compact | full | range) returning
  changed_lines while preserving full unified diff and +N/-M line counts via side-channel
  for Desktop inline_diff (single-file, V4A multi-file, remote snapshot=None) and
  agent/turn_summary.py.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


class TestSearchFilesContextCap:
    def test_context_over_5_is_clamped_with_note(self, tmp_path, monkeypatch):
        from tools.builtin.files.models import MAX_SEARCH_CONTEXT
        from tools.builtin.files.tool import search_tool

        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "sample.txt"
        lines = [f"line {i}" for i in range(1, 51)]
        lines[24] = "TARGET_NEEDLE_HERE"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")

        assert MAX_SEARCH_CONTEXT == 5
        raw = search_tool(pattern="TARGET_NEEDLE_HERE", path=str(target), context=20, task_id="t_ctx_cap")
        data = json.loads(raw)
        assert "_note" in data
        assert "clamped from 20 to 5" in data["_note"]
        assert "read_file" in data["_note"]
        # At most 1 match + 5 before + 5 after = 11 lines.
        assert data["total_count"] <= 11


class TestReadFileBalancedDefaults:
    def test_default_read_limit_is_800_and_char_budget_is_48k(self, tmp_path, monkeypatch):
        from tools.builtin.files.models import DEFAULT_READ_LIMIT
        from tools.builtin.files.tool import _DEFAULT_MAX_READ_CHARS, read_file_tool

        assert DEFAULT_READ_LIMIT == 800
        assert _DEFAULT_MAX_READ_CHARS == 48_000

        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        monkeypatch.chdir(tmp_path)

        many_lines = tmp_path / "many.txt"
        many_lines.write_text("".join(f"row {i}\n" for i in range(1, 1201)), encoding="utf-8")
        res_lines = json.loads(read_file_tool(str(many_lines), task_id="t_read_800"))
        assert res_lines["truncated"] is True
        assert res_lines["total_lines"] == 1200
        assert "800|row 800" in res_lines["content"]
        assert "801|row 801" not in res_lines["content"]

        wide_lines = tmp_path / "wide.txt"
        wide_lines.write_text("".join(f"row {i}: " + ("x" * 180) + "\n" for i in range(1, 501)), encoding="utf-8")
        res_chars = json.loads(read_file_tool(str(wide_lines), task_id="t_read_48k"))
        assert res_chars["truncated"] is True
        assert res_chars["truncated_by"] == "bytes"
        assert res_chars["next_offset"] > 1
        assert len(res_chars["content"]) <= 48_000


class TestPatchCompactAndSideChannel:
    def test_patch_compact_range_and_full_modes(self, tmp_path, monkeypatch):
        from tools.builtin.files.tool import patch_tool, read_file_tool

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".hermes").mkdir(exist_ok=True)
        target = tmp_path / "app.py"
        target.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")
        read_file_tool(str(target), task_id="t_patch_modes")

        # Default compact mode: exact clean replace drops redundant diff, keeps changed_lines.
        compact = json.loads(patch_tool(path=str(target), old_string="beta = 2", new_string="beta = 20\ndelta = 4", task_id="t_patch_modes"))
        assert compact["success"] is True
        assert "changed_lines" in compact and "(+2/-1)" in compact["changed_lines"]
        assert "diff" not in compact

        # Explicit full mode keeps full unified diff AND changed_lines.
        (tmp_path / ".hermes" / "config.yaml").write_text("file_tools:\n  patch_diff_mode: full\n", encoding="utf-8")
        full = json.loads(patch_tool(path=str(target), old_string="gamma = 3", new_string="gamma = 30", task_id="t_patch_modes"))
        assert full["success"] is True
        assert "diff" in full and "+gamma = 30" in full["diff"]
        assert "changed_lines" in full

        # Explicit range mode omits diff even for V4A multi-file patches.
        (tmp_path / ".hermes" / "config.yaml").write_text("file_tools:\n  patch_diff_mode: range\n", encoding="utf-8")
        v4a = (
            "*** Begin Patch\n"
            f"*** Update File: {target}\n"
            "@@\n"
            "-alpha = 1\n"
            "+alpha = 10\n"
            "*** End Patch\n"
        )
        ranged = json.loads(patch_tool(patch=v4a, task_id="t_patch_modes"))
        assert ranged["success"] is True
        assert "diff" not in ranged
        assert "changed_lines" in ranged

    def test_executor_sidechannel_preserves_inline_diff_and_turn_summary_for_compact_and_v4a(
        self, tmp_path, monkeypatch,
    ):
        from agent.display import extract_edit_diff
        from agent.tool_executor import execute_tool_calls_sequential
        from agent.turn_summary import TurnSummaryCollector
        from tools.builtin.files.tool import read_file_tool

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".hermes").mkdir(exist_ok=True)

        f1 = tmp_path / "one.py"
        f2 = tmp_path / "two.py"
        f1.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 30)) + "\n", encoding="utf-8")
        f2.write_text("\n".join(f"other_{i} = {i}" for i in range(1, 30)) + "\n", encoding="utf-8")
        read_file_tool(str(f1), task_id="t_sc")
        read_file_tool(str(f2), task_id="t_sc")

        collector = TurnSummaryCollector()
        metadata_diffs: list[str | None] = []
        complete_diffs: list[str | None] = []

        def on_metadata(tc_id, name, args, result):
            # snapshot=None mimics SSH/Docker remote patch and V4A multi-file where only result["diff"] exists.
            metadata_diffs.append(extract_edit_diff(name, result, function_args=args, snapshot=None))
            return {}

        def on_complete(tc_id, name, args, result):
            complete_diffs.append(extract_edit_diff(name, result, function_args=args, snapshot=None))

        def on_progress(event_type, name=None, preview=None, args=None, **kwargs):
            if event_type == "tool.completed":
                collector.record_tool(name, result=kwargs.get("result"), is_error=bool(kwargs.get("is_error")))

        agent = SimpleNamespace(
            session_id="sess_sc",
            valid_tool_names=["patch"],
            enabled_toolsets=None,
            disabled_toolsets=None,
            quiet_mode=True,
            verbose_logging=False,
            log_prefix="",
            log_prefix_chars=80,
            tool_progress_mode="all",
            _interrupt_requested=False,
            _incremental_persistence_failed=False,
            _current_tool=None,
            _tool_dedup_tracker=None,
            _checkpoint_mgr=SimpleNamespace(enabled=False),
            _subdirectory_hints=SimpleNamespace(check_tool_call=lambda *a, **k: ""),
            _tool_guardrails=SimpleNamespace(
                before_call=lambda *a, **k: SimpleNamespace(allows_execution=True, blocked=False, reason=None, action="allow", message=None),
                record_persisted_result=lambda *a, **k: None,
            ),
            context_compressor=SimpleNamespace(context_length=200_000),
            tool_start_callback=None,
            tool_complete_callback=on_complete,
            tool_progress_callback=on_progress,
            tool_result_metadata_callback=on_metadata,
            _touch_activity=lambda *a, **k: None,
            _append_guardrail_observation=lambda name, args, res, **k: res,
            _record_file_mutation_result=lambda *a, **k: None,
            _tool_result_content_for_active_model=lambda name, res: res,
            _flush_messages_to_session_db=lambda msgs: True,
            _apply_pending_steer_to_tool_results=lambda *a, **k: None,
            _should_emit_quiet_tool_messages=lambda: False,
            _should_start_quiet_spinner=lambda: False,
            _vprint=lambda *a, **k: None,
            _safe_print=lambda *a, **k: None,
            _run_tool_request_middleware=lambda name, args, **k: SimpleNamespace(blocked=False, args=args, trace=[], result=None),
            _run_tool_execution_middleware=lambda name, args, execute, **k: SimpleNamespace(
                result=execute(args), args=args, middleware_trace=[], blocked=False, dispatched=True, data_use=frozenset(),
            ),
            _emit_post_tool_call_hook=lambda *a, **k: None,
            _emit_pre_tool_call_hook=lambda *a, **k: None,
            _memory_manager=None,
            _delegate_spinner=None,
            _current_turn_id="turn_1",
            _current_api_request_id="req_1",
            _tool_worker_threads_lock=threading.Lock(),
            _tool_worker_threads=set(),
        )
        # 1) Exact single-file replace
        tc_replace = SimpleNamespace(
            id="call_replace_1",
            function=SimpleNamespace(
                name="patch",
                arguments=json.dumps({"path": str(f1), "old_string": "line_5 = 5", "new_string": "line_5 = 50\nline_5b = 51"}),
            ),
        )
        # 2) V4A multi-file patch with >400-char diff
        v4a_text = (
            "*** Begin Patch\n"
            f"*** Update File: {f1}\n"
            "@@\n"
            + "".join(f"-line_{i} = {i}\n+line_{i} = {i * 100}\n" for i in range(10, 22))
            + f"*** Update File: {f2}\n"
            "@@\n"
            + "".join(f"-other_{i} = {i}\n+other_{i} = {i * 100}\n" for i in range(10, 22))
            + "*** End Patch\n"
        )
        tc_v4a = SimpleNamespace(
            id="call_v4a_2",
            function=SimpleNamespace(name="patch", arguments=json.dumps({"patch": v4a_text})),
        )
        messages: list[dict] = []
        execute_tool_calls_sequential(
            agent, SimpleNamespace(tool_calls=[tc_replace, tc_v4a]), messages, "t_sc",
        )

        # Model-visible messages are compacted.
        model_replace = json.loads(messages[0]["content"])
        assert "diff" not in model_replace
        assert "changed_lines" in model_replace
        model_v4a = json.loads(messages[1]["content"])
        assert len(model_v4a.get("diff", "")) <= 460

        # Side-channel delivered FULL diffs to Desktop metadata (inline_diff) while keeping
        # tool_complete_callback's result aligned with the persisted model row when metadata
        # callback is wired; without metadata callback (CLI path), tool_complete_callback gets
        # the full diff directly.
        assert len(metadata_diffs) == 2 and all(isinstance(d, str) and d for d in metadata_diffs)
        assert "+line_5 = 50" in metadata_diffs[0] and "+line_5b = 51" in metadata_diffs[0]
        assert "+other_21 = 2100" in metadata_diffs[1]
        assert len(complete_diffs) == 2

        # TurnSummaryCollector counted exact lines across BOTH edits:
        # replace: +2 -1; v4a: f1 (+12 -12) + f2 (+12 -12) => total +26 -25.
        assert collector.tally.has_line_deltas is True
        assert collector.tally.lines_added == 26
        assert collector.tally.lines_removed == 25

        # CLI path (no tool_result_metadata_callback): tool_complete_callback receives full diff.
        cli_diffs: list[str | None] = []
        agent.tool_result_metadata_callback = None
        agent.tool_complete_callback = lambda tc_id, name, args, result: cli_diffs.append(
            extract_edit_diff(name, result, function_args=args, snapshot=None)
        )
        tc_cli = SimpleNamespace(
            id="call_replace_cli",
            function=SimpleNamespace(
                name="patch",
                arguments=json.dumps({"path": str(f1), "old_string": "line_1 = 1", "new_string": "line_1 = 99"}),
            ),
        )
        execute_tool_calls_sequential(agent, SimpleNamespace(tool_calls=[tc_cli]), [], "t_sc")
        assert len(cli_diffs) == 1 and isinstance(cli_diffs[0], str) and "+line_1 = 99" in cli_diffs[0]

    def test_turn_summary_fallback_parses_changed_lines_without_diff(self):
        from agent.turn_summary import TurnSummaryCollector

        collector = TurnSummaryCollector()
        compact_payload = json.dumps({
            "success": True,
            "changed_lines": "L10-L14 (+5/-2), L30 (+1/-1)",
            "files_modified": ["foo.py"],
        })
        collector.record_tool("patch", result=compact_payload)
        assert collector.tally.has_line_deltas is True
        assert collector.tally.lines_added == 6
        assert collector.tally.lines_removed == 3
