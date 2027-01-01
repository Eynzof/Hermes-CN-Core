"""Migration regression: read_file / skill_view moved to the unified result-dedup store.

The legacy stub shapes and trigger conditions stay byte-compatible; the retired behaviour is
the read_file dedup BLOCK (D7: a hit is always a stub — the consecutive-read guard on real
reads, count>=4, is a different mechanism and stays).
"""

from __future__ import annotations

import importlib.util
import json
import os

import pytest

from tools.file_tools import read_file_tool
from tools.file_tools_read_tracking import _invalidate_dedup_for_path
from tools.file_tools_write_guards import (
    _READ_DEDUP_STATUS_MESSAGE,
    _is_internal_file_tool_content,
)
from tools.result_dedup import (
    dedup_task_key,
    get_result_dedup_store,
    reset_all_result_dedup,
    reset_result_dedup,
)


@pytest.fixture(autouse=True)
def _clean_store():
    reset_all_result_dedup()
    yield
    reset_all_result_dedup()


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "big.txt"
    path.write_text("".join(f"line {i:03d}\n" for i in range(1, 401)), encoding="utf-8")
    return path


def _read(path, **kwargs):
    return json.loads(read_file_tool(str(path), task_id=kwargs.pop("task_id", "t-mig"), **kwargs))


# ── read_file ────────────────────────────────────────────────────────────────


def test_read_file_repeat_stub_keeps_legacy_fields_and_message(workspace):
    first = _read(workspace, offset=1, limit=50)
    assert "content" in first and first.get("dedup") is None

    stub = _read(workspace, offset=1, limit=50)
    assert set(stub) == {"status", "message", "path", "dedup", "content_returned"}
    assert stub["status"] == "unchanged"
    assert stub["message"] == _READ_DEDUP_STATUS_MESSAGE
    assert stub["dedup"] is True
    assert stub["content_returned"] is False
    assert stub["path"] == str(workspace)

    # the legacy guard still recognizes the stub as internal display text, not file bytes
    assert _is_internal_file_tool_content(stub["message"]) is True
    assert _is_internal_file_tool_content(json.dumps(stub)) is True


def test_read_file_coverage_interval_served_then_stub(workspace):
    _read(workspace, offset=1, limit=300)
    # fully inside the served range → stub
    covered = _read(workspace, offset=100, limit=100)
    assert covered.get("dedup") is True
    assert "lines 100-199 already in your earlier" in covered["message"]
    assert covered["message"].startswith("File unchanged since last read.")

    # partially outside the served range → real read
    partial = _read(workspace, offset=301, limit=100)
    assert partial.get("dedup") is None
    assert "line 301" in partial["content"]


def test_read_file_version_change_invalidates(workspace):
    _read(workspace, offset=1, limit=50)
    assert _read(workspace, offset=1, limit=50).get("dedup") is True

    workspace.write_text(workspace.read_text(encoding="utf-8") + "line 401\n", encoding="utf-8")
    fresh = _read(workspace, offset=1, limit=50)
    assert fresh.get("dedup") is None
    assert "content" in fresh


def test_read_file_write_invalidates_entry(workspace):
    _read(workspace, offset=1, limit=50)
    task_key = dedup_task_key("t-mig")
    store = get_result_dedup_store()
    assert store.is_served(task_key, "read_file", (str(workspace), 1, 50)) is True

    _invalidate_dedup_for_path(str(workspace), "t-mig")
    assert store.is_served(task_key, "read_file", (str(workspace), 1, 50)) is False


def test_read_file_boundary_reset_serves_one_full_read_then_stubs(workspace):
    _read(workspace, offset=1, limit=50)
    assert _read(workspace, offset=1, limit=50).get("dedup") is True

    reset_result_dedup("t-mig")

    fresh = _read(workspace, offset=1, limit=50)
    assert fresh.get("dedup") is None
    assert "line 001" in fresh["content"]
    assert _read(workspace, offset=1, limit=50).get("dedup") is True


def test_read_file_repeated_stub_never_blocks(workspace):
    _read(workspace, offset=1, limit=50)
    for _ in range(4):
        result = _read(workspace, offset=1, limit=50)
        assert result.get("dedup") is True
        assert "error" not in result


def test_read_file_consecutive_guard_on_real_reads_is_preserved(workspace):
    """A file that keeps changing bypasses dedup, so the count>=4 loop guard still fires."""
    last = None
    for i in range(4):
        workspace.write_text(f"rev {i}\n" + "x" * (200 + i) + "\n", encoding="utf-8")
        last = _read(workspace, offset=1, limit=50)
    assert "error" in last
    assert "BLOCKED" in last["error"]
    assert last.get("already_read") == 4


def test_read_file_no_task_id_and_other_task_never_dedup(workspace):
    first = json.loads(read_file_tool(str(workspace), offset=1, limit=50, task_id=None))
    second = json.loads(read_file_tool(str(workspace), offset=1, limit=50, task_id=None))
    assert first.get("dedup") is None and second.get("dedup") is None

    _read(workspace, offset=1, limit=50, task_id="task-a")
    other = _read(workspace, offset=1, limit=50, task_id="task-b")
    assert other.get("dedup") is None


def test_read_file_programmatic_reads_always_return_content(workspace):
    from tools.file_tools_read_tracking import programmatic_tool_call

    _read(workspace, offset=1, limit=50)
    with programmatic_tool_call():
        result = _read(workspace, offset=1, limit=50)
    assert result.get("dedup") is None
    assert "line 001" in result["content"]


# ── skill_view ───────────────────────────────────────────────────────────────


def test_skill_view_stub_shape_and_setup_needed(monkeypatch, tmp_path):
    from tools.result_dedup_policies import SKILL_VIEW_DEDUP_MESSAGE, dedup_skill_view_result

    monkeypatch.setattr("tools.skill_provenance.is_background_review", lambda: False)
    result = json.dumps({"success": True, "name": "demo", "content": "# Demo\n"})
    assert dedup_skill_view_result("t-sv", "demo", None, {"name": "demo"}, result) is None

    stub = json.loads(dedup_skill_view_result("t-sv", "demo", None, {"name": "demo"}, result))
    assert stub == {
        "success": True, "status": "unchanged", "name": "demo", "file": "SKILL.md",
        "dedup": True, "content_returned": False, "message": SKILL_VIEW_DEDUP_MESSAGE,
    }

    # setup_needed payloads are never cached
    setup = {"name": "demo", "setup_needed": True}
    other = json.dumps({"success": True, "name": "demo", "setup_needed": True})
    assert dedup_skill_view_result("t-sv2", "demo", None, setup, other) is None
    assert dedup_skill_view_result("t-sv2", "demo", None, setup, other) is None


def test_skills_tool_dedup_module_is_gone():
    assert importlib.util.find_spec("tools.skills_tool_dedup") is None


def test_computer_use_dedup_stays_independent():
    from tools.result_dedup_policies import KEYED_TOOL_POLICIES, POLICY_BY_TOOL

    assert "computer_use" not in POLICY_BY_TOOL
    assert "computer_use" not in KEYED_TOOL_POLICIES
    from tools.computer_use.tool import reset_screenshot_dedup
    assert callable(reset_screenshot_dedup)
