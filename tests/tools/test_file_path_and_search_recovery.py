"""read_file single-line cap & missing-path hints; search_files empty-pattern preflight."""

import json

from tools.file_tools import read_file_tool, search_tool


def test_read_file_oversized_single_line_capped_at_2000_chars(tmp_path):
    from tools.file_tools import _apply_char_budget, _truncate_to_char_budget

    # Budget-layer contract: even when max_chars is 24K, a lone huge line is excerpted at 2K chars.
    kept, lines_kept, truncated = _truncate_to_char_budget("x" * 100_000, 24_000)
    assert truncated is True and lines_kept == 1 and len(kept) == 2_000
    rd: dict = {}
    _apply_char_budget(rd, "x" * 100_000, 1, 1, 24_000)
    assert len(rd["content"]) == 2_000 and rd["truncated_lines"] is True
    assert "2,000" in rd["hint"] and "100,000" in rd["hint"] and rd["next_offset"] == 2

    # End-to-end read_file also never emits more than ~2K chars on a 100 KB minified line.
    f = tmp_path / "bundle.min.js"
    f.write_text("x" * 100_000, encoding="utf-8")
    res = json.loads(read_file_tool(str(f), offset=1, limit=10, task_id="long-line-test"))
    assert res.get("content")
    body_line = res["content"].split("|", 1)[1] if "|" in res["content"] else res["content"]
    assert len(body_line) <= 2_020


def test_read_missing_file_in_existing_folder_ranks_tiers(tmp_path):
    (tmp_path / "config.yaml").write_text("a: 1\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("pass\n", encoding="utf-8")
    missing = str(tmp_path / "confg.yaml")  # edit distance 1 from config.yaml
    res = json.loads(read_file_tool(missing, task_id="missing-similar-test"))
    assert res["error"].startswith("File not found:")
    assert any(s.endswith("config.yaml") for s in res.get("similar_files", []))
    assert "Did you mean" in (res.get("hint") or "")


def test_read_missing_folder_reports_nearest_existing_parent(tmp_path, monkeypatch):
    # Disable unicode variant probe noise by simply using ASCII names.
    sub = tmp_path / "missing_dir"
    target = sub / "config.yaml"
    (tmp_path / "config.yaml").write_text("a: 1\n", encoding="utf-8")
    res = json.loads(read_file_tool(str(target), task_id="missing-parent-test"))
    hint = res.get("hint") or ""
    assert f"The folder {sub} does not exist." in hint
    assert "The nearest folder that does is" in hint
    assert str(tmp_path) in hint


def test_search_files_rejects_empty_pattern_before_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "tools.file_tools._get_file_ops",
        lambda task_id: (_ for _ in ()).throw(AssertionError("engine must not be called")),
    )
    for target in ("content", "files"):
        out = json.loads(search_tool("", target=target, path=str(tmp_path)))
        assert out.get("error") and "non-empty" in out["error"]
        out_ws = json.loads(search_tool("   ", target=target, path=str(tmp_path)))
        assert out_ws.get("error") and "non-empty" in out_ws["error"]


def test_search_files_valid_pattern_still_reaches_engine(tmp_path):
    f = tmp_path / "sample.py"
    f.write_text("needle_value = 42\n", encoding="utf-8")
    res = json.loads(search_tool("needle_value", target="content", path=str(tmp_path)))
    assert not res.get("error")
    assert res.get("total_count", 0) >= 1 or res.get("matches")
