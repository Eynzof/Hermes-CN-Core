"""write_file's overwrite guard keeps its safety intent but names the exact next step."""

from __future__ import annotations

import json

from tools.file_tools import clear_file_ops_cache, write_file_tool
from tools.registry import registry


def _write(path, task, content):
    result = registry.dispatch("write_file", {"path": str(path), "content": content}, task_id=task)
    assert isinstance(result, str)
    return json.loads(result)


def _read(path, task, **kwargs):
    result = registry.dispatch("read_file", {"path": str(path), **kwargs}, task_id=task)
    assert isinstance(result, str)
    return json.loads(result)


def test_unseen_existing_file_refusal_names_read_file_and_next_offset(tmp_path):
    path = tmp_path / "existing.py"
    path.write_text("original\n", encoding="utf-8")
    task = "guard-next-step-unseen"
    try:
        refused = _write(path, task, "replacement\n")
        assert refused.get("stale_write_blocked") is True, refused
        error = refused["error"]
        assert "Refusing to overwrite" in error
        assert "The file was NOT modified." in error
        assert "Next step: call read_file(path=" in error
        assert "next_offset" in error and "truncated" in error
        assert "or use patch(path=..." in error
        assert path.read_text(encoding="utf-8") == "original\n"
    finally:
        clear_file_ops_cache(task)


def test_refusal_message_for_a_blind_patch_still_names_the_read_step(tmp_path):
    path = tmp_path / "blind.py"
    path.write_text("one\ntwo\n", encoding="utf-8")
    task = "guard-next-step-blind"
    try:
        patched = registry.dispatch("patch", {"path": str(path), "old_string": "one", "new_string": "ONE"}, task_id=task)
        assert "error" not in json.loads(patched)
        refused = _write(path, task, "rewritten\n")
        assert refused.get("stale_write_blocked") is True
        error = refused["error"]
        assert "Your patch changed this file" in error
        assert "Next step: call read_file(path=" in error
        assert path.read_text(encoding="utf-8") == "ONE\ntwo\n"
    finally:
        clear_file_ops_cache(task)


def test_full_read_heals_the_guard_and_the_overwrite_lands(tmp_path):
    path = tmp_path / "large.txt"
    path.write_text("".join(f"line {i}\n" for i in range(1, 20)), encoding="utf-8")
    task = "guard-next-step-heal"
    try:
        refused = _write(path, task, "merged\n")
        assert refused.get("stale_write_blocked") is True
        read = _read(path, task)
        assert read.get("truncated") is False
        written = _write(path, task, "merged\n")
        assert "error" not in written and not written.get("stale_write_blocked"), written
        assert path.read_text(encoding="utf-8") == "merged\n"
    finally:
        clear_file_ops_cache(task)
