"""Per-tool result-dedup behaviour (Form B fingerprints, Form C cross-tool, media keyed)."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from tools.result_dedup import (
    dedup_task_key,
    get_result_dedup_store,
    reset_all_result_dedup,
    xxh64_hex,
)
from tools.result_dedup_dispatch import maybe_dedup_tool_result
from tools.result_dedup_policies import (
    media_dedup_hit,
    media_dedup_record,
)


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch):
    import hermes_cli.config as config_module
    import tools.web_result_cache as web_cache

    monkeypatch.setattr(config_module, "load_config_readonly", dict)
    monkeypatch.setattr(web_cache, "cache_enabled", lambda: True)
    monkeypatch.setattr(web_cache, "ttl_seconds", lambda: 1200.0)
    reset_all_result_dedup()
    yield
    reset_all_result_dedup()


def _dispatch(tool_name, args, result, task_id="t1", budget=None):
    return maybe_dedup_tool_result(tool_name=tool_name, args=args, task_id=task_id,
                                   result=result, budget=budget)


def _first_and_second(tool_name, args, result, task_id="t1", budget=None):
    first = _dispatch(tool_name, args, result, task_id, budget=budget)
    assert first is not None, f"{tool_name} should be a dedup candidate"
    assert first.replacement is None
    first.finalize(result)
    second = _dispatch(tool_name, args, result, task_id, budget=budget)
    assert second is not None and second.replacement is not None, f"{tool_name} repeat should stub"
    return json.loads(second.replacement)


def _search_result(n=20):
    return json.dumps({"matches": [
        {"file": f"src/f{i}.py", "line": i + 1, "text": "x" * 40} for i in range(n)
    ], "total_count": n})


# ── search_files ─────────────────────────────────────────────────────────────


def test_search_files_repeat_returns_valid_stub():
    args = {"pattern": "needle", "path": "src"}
    result = _search_result()
    stub = _first_and_second("search_files", args, result)
    assert stub["status"] == "unchanged"
    assert stub["dedup"] is True and stub["content_returned"] is False
    assert stub["tool"] == "search_files"
    assert stub["earlier"]["tool"] == "search_files"
    assert stub["earlier"]["seq"] >= 1
    assert stub["earlier"]["chars"] == len(result)
    assert stub["saved_chars"] > 0
    assert "hint" in stub


def test_search_files_different_args_returns_full_result():
    result = _search_result()
    p1 = _dispatch("search_files", {"pattern": "a"}, result)
    p1.finalize(result)
    p2 = _dispatch("search_files", {"pattern": "b"}, result)
    assert p2.replacement is None


def test_search_files_changed_result_is_not_stubbed():
    args = {"pattern": "needle"}
    r1 = _search_result(20)
    p1 = _dispatch("search_files", args, r1)
    p1.finalize(r1)
    r2 = _search_result(21)
    p2 = _dispatch("search_files", args, r2)
    assert p2.replacement is None


def test_search_files_error_and_small_results_are_not_recorded():
    args = {"pattern": "x"}
    err = '{"error": "Path not found: /nope", "success": false}'
    assert _dispatch("search_files", args, err) is None
    small = '{"matches": []}'
    assert _dispatch("search_files", args, small) is None
    # nothing recorded, so the next big result is served in full
    plan = _dispatch("search_files", args, _search_result())
    assert plan is not None and plan.replacement is None


def test_search_files_other_task_and_no_task_are_isolated():
    args = {"pattern": "needle"}
    result = _search_result()
    p = _dispatch("search_files", args, result, task_id="task-a")
    p.finalize(result)
    other = _dispatch("search_files", args, result, task_id="task-b")
    assert other.replacement is None
    assert _dispatch("search_files", args, result, task_id=None) is None


def test_dedup_disabled_config_bypasses_everything(monkeypatch):
    import hermes_cli.config as config_module
    monkeypatch.setattr(config_module, "load_config_readonly",
                        lambda: {"result_dedup": {"enabled": False}})
    args = {"pattern": "needle"}
    result = _search_result()
    assert _dispatch("search_files", args, result) is None


def test_per_tool_min_tokens_override(monkeypatch):
    import hermes_cli.config as config_module
    monkeypatch.setattr(config_module, "load_config_readonly",
                        lambda: {"result_dedup": {"tools": {"search_files": {"min_tokens": 10_000}}}})
    result = _search_result(5)
    assert _dispatch("search_files", {"pattern": "needle"}, result) is None


def test_global_min_tokens_governs_default_policies(monkeypatch):
    import hermes_cli.config as config_module
    args = {"pattern": "needle"}
    result = _search_result(4)
    assert 0 < len(result) // 4 < 120  # under the shipped 120 floor
    # A raised global floor is honoured by policies that follow the config default.
    monkeypatch.setattr(config_module, "load_config_readonly",
                        lambda: {"result_dedup": {"min_tokens": 10_000}})
    assert _dispatch("search_files", args, result) is None
    # A zero global floor lets small default-policy results through again, while a policy
    # with its own designed threshold (todo_list 500) still keeps it.
    monkeypatch.setattr(config_module, "load_config_readonly",
                        lambda: {"result_dedup": {"min_tokens": 0}})
    stub = _first_and_second("search_files", args, result)
    assert stub["dedup"] is True
    todo = json.dumps({"todos": [{"id": "1", "content": "x", "status": "pending"}]})
    assert _dispatch("todo_list", {"todos": None}, todo) is None


# ── skills_list / session_search / todo_list / kanban / terminal / catalog ───


def test_skills_list_repeat_stub_and_category_isolation():
    result = json.dumps({"skills": [{"name": f"skill-{i}", "description": "d" * 60} for i in range(10)]})
    stub = _first_and_second("skills_list", {"category": None}, result)
    assert stub["tool"] == "skills_list"
    assert _dispatch("skills_list", {"category": "other"}, result).replacement is None


def test_session_search_repeat_stub():
    result = json.dumps({"matches": [{"session_id": i, "snippet": "s" * 60} for i in range(10)]})
    stub = _first_and_second("session_search", {"query": "needle", "limit": 5}, result)
    assert stub["earlier"]["lines"] > 0


def test_todo_list_read_only_and_500_token_floor():
    big = json.dumps({"todos": [{"content": "t" * 50, "status": "pending"} for _ in range(40)]})
    assert len(big) >= 2000
    assert _dispatch("todo_list", {"todos": [{"content": "x", "status": "pending"}]}, big) is None
    stub = _first_and_second("todo_list", {}, big)
    assert stub["dedup"] is True
    # below the 500-token floor: never deduped
    small = json.dumps({"todos": [{"content": "short", "status": "pending"}]})
    assert _dispatch("todo_list", {}, small) is None


@pytest.mark.parametrize("tool,args", [
    ("kanban_show", {"task_id": 7}),
    ("kanban_list", {"status": "open"}),
    ("kanban_attachments", {"task_id": 7}),
    ("read_terminal", {"start_line": 1, "count": 200}),
    ("manage_catalog", {"action": "search", "kind": "tool", "query": "browser"}),
    ("feishu_doc_read", {"doc_token": "doccn123"}),
])
def test_form_b_tools_repeat_stub(tool, args):
    result = json.dumps({"data": [{"id": i, "text": "y" * 40} for i in range(25)]})
    stub = _first_and_second(tool, args, result)
    assert stub["dedup"] is True and stub["tool"] == tool


def test_manage_catalog_non_search_action_is_not_a_candidate():
    result = json.dumps({"data": [{"id": i, "text": "y" * 40} for i in range(25)]})
    assert _dispatch("manage_catalog", {"action": "install", "name": "x"}, result) is None


# ── web class ────────────────────────────────────────────────────────────────


def _web_search_result(n=12):
    return json.dumps({"results": [{"url": f"https://e.com/{i}", "title": "t" * 40, "snippet": "s" * 80}
                                   for i in range(n)]})


def test_web_search_repeat_stub_and_query_normalization():
    result = _web_search_result()
    stub = _first_and_second("web_search", {"query": "  Foo   Bar ", "limit": 5}, result)
    assert stub["tool"] == "web_search"
    # case/whitespace variant shares the same normalized key, same limit bucket
    again = _dispatch("web_search", {"query": "foo bar", "limit": 4}, result)
    assert again is not None and again.replacement is not None


def test_web_search_ttl_expiry_returns_full_result():
    result = _web_search_result()
    args = {"query": "fresh query"}
    plan = _dispatch("web_search", args, result)
    plan.finalize(result)
    task_key = dedup_task_key("t1")
    store = get_result_dedup_store()
    entry = store.lookup(task_key, "web_search", ("fresh query", 10), ttl_s=None, require_served=False)
    assert entry is not None
    entry.created_at -= 2 * 3600  # older than the 20-minute web TTL
    again = _dispatch("web_search", args, result)
    assert again is not None and again.replacement is None


def test_web_search_disabled_cache_turns_web_dedup_off(monkeypatch):
    import tools.web_result_cache as web_cache
    monkeypatch.setattr(web_cache, "cache_enabled", lambda: False)
    result = _web_search_result()
    assert _dispatch("web_search", {"query": "q"}, result) is None


def test_web_search_error_or_rescued_results_are_not_recorded():
    args = {"query": "q"}
    err = json.dumps({"results": [{"url": "https://e.com", "error": "Blocked: SSRF"}] * 12})
    assert _dispatch("web_search", args, err) is None
    rescued = json.dumps({"rescued_from": "fallback", "results": [{"title": "t" * 200}] * 12})
    assert _dispatch("web_search", args, rescued) is None
    plan = _dispatch("web_search", args, _web_search_result())
    assert plan is not None and plan.replacement is None


def test_web_extract_repeat_stub_and_url_normalization():
    result = json.dumps({"results": [{"url": "https://example.com/a", "content": "z" * 1200}]})
    stub = _first_and_second("web_extract", {"urls": ["HTTPS://Example.com/a#frag"], "format": "markdown"}, result)
    assert stub["tool"] == "web_extract"
    variant = _dispatch("web_extract", {"urls": ["https://example.com/a"], "format": "markdown"}, result)
    assert variant is not None and variant.replacement is not None


def test_web_extract_persisted_result_points_at_spill_file():
    args = {"urls": ["https://example.com/big"], "format": "markdown"}
    result = json.dumps({"results": [{"url": "https://example.com/big", "content": "z" * 4000}]})
    plan = _dispatch("web_extract", args, result)
    assert plan is not None and plan.replacement is None
    persisted = ("<persisted-output>\nFull output saved to: /tmp/spill-extract.txt\n"
                 "preview ...\n</persisted-output>")
    plan.finalize(persisted)
    again = _dispatch("web_extract", args, result)
    assert again is not None
    stub = json.loads(again.replacement)
    assert stub["persisted_output"] == "/tmp/spill-extract.txt"
    assert stub["persisted_output"] in stub["message"]
    # the body is not claimed to be in context
    assert "still in your context" not in stub["message"]


def test_x_search_repeat_stub():
    result = json.dumps({"results": [{"id": i, "text": "t" * 80} for i in range(12)]})
    stub = _first_and_second("x_search", {"query": "AI", "limit": 10}, result)
    assert stub["tool"] == "x_search"


# ── Form C: cross-tool identical content ────────────────────────────────────


def test_cross_tool_content_digest_hit_points_at_earlier_tool():
    store = get_result_dedup_store()
    task_key = dedup_task_key("t1")
    body = "shared body " * 80
    # earlier read_file (recorded by ReadFilePolicy with the gutter-stripped content digest)
    from tools.result_dedup import DedupEntry
    store.record(task_key, DedupEntry(
        namespace="read_file", key=("/tmp/x.txt", 1, 400), digest="", tool="read_file",
        content_digest=xxh64_hex(body), chars=len(body), lines=10, tokens=len(body) // 4,
        path="/tmp/x.txt"))
    result = json.dumps({"content": body, "meta": "other tool payload " * 80})
    plan = _dispatch("search_files", {"pattern": "shared"}, result)
    assert plan is not None and plan.replacement is not None
    stub = json.loads(plan.replacement)
    assert stub["earlier"]["tool"] == "read_file"
    assert stub["status"] == "unchanged"


def test_cross_tool_hit_does_not_fire_across_generations():
    from tools.result_dedup import DedupEntry, reset_result_dedup
    store = get_result_dedup_store()
    task_key = dedup_task_key("t1")
    body = "shared body " * 80
    store.record(task_key, DedupEntry(
        namespace="read_file", key=("/tmp/y.txt", 1, 400), digest="", tool="read_file",
        content_digest=xxh64_hex(body), chars=len(body), lines=10, tokens=len(body) // 4))
    reset_result_dedup("t1")
    result = json.dumps({"content": body, "meta": "other tool payload " * 80})
    plan = _dispatch("search_files", {"pattern": "shared"}, result)
    assert plan is not None and plan.replacement is None


# ── vision / video (keyed) ──────────────────────────────────────────────────


def _vision_result(analysis="A cat sits on a mat."):
    return json.dumps({"success": True, "analysis": analysis, "model": "m"})


def test_vision_local_file_repeat_stub_and_change_miss(tmp_path):
    img = tmp_path / "cat.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 200)
    source, q, route = str(img), "What is this?", "aux:m"
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, route=route) is None
    media_dedup_record("vision_analyze", "t1", source=source, question=q, result=_vision_result(), route=route)
    stub = json.loads(media_dedup_hit("vision_analyze", "t1", source=source, question=q, route=route))
    assert stub["dedup"] is True and stub["status"] == "unchanged"
    assert stub["tool"] == "vision_analyze"

    # different question, region or route: miss
    assert media_dedup_hit("vision_analyze", "t1", source=source, question="Other?", route=route) is None
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, region=[0, 0, 10, 10], route=route) is None
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, route="native") is None

    # changed file (different bytes + mtime) misses
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 200)
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, route=route) is None


def test_vision_url_uses_ttl_and_expires():
    source, q, route = "https://example.com/cat.png", "Describe", "aux:m"
    media_dedup_record("vision_analyze", "t1", source=source, question=q, result=_vision_result(), route=route)
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, route=route) is not None
    store = get_result_dedup_store()
    key = None
    # find the recorded entry via the store's served entries
    from tools.result_dedup_policies import VISION_POLICY
    from tools.result_dedup import DedupCallContext
    from tools.result_dedup_policies import _media_ctx
    ctx = _media_ctx("vision_analyze", "t1", source, q, None, route)
    key = VISION_POLICY.key(ctx)
    entry = store.lookup(dedup_task_key("t1"), "vision_analyze", key, require_served=False)
    assert entry is not None
    entry.created_at -= 31 * 60  # older than the 30-minute default vision TTL
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, route=route) is None


def test_vision_errors_are_not_recorded():
    source, q, route = "https://example.com/err.png", "Describe", "aux:m"
    media_dedup_record("vision_analyze", "t1", source=source, question=q,
                       result=json.dumps({"success": False, "error": "too large"}), route=route)
    assert media_dedup_hit("vision_analyze", "t1", source=source, question=q, route=route) is None


def test_media_normalizes_question_whitespace():
    source, route = "https://example.com/q.png", "aux:m"
    media_dedup_record("vision_analyze", "t1", source=source, question="  What   is this? ",
                       result=_vision_result(), route=route)
    assert media_dedup_hit("vision_analyze", "t1", source=source, question="What is this?", route=route) is not None


def test_vision_handler_short_circuits_and_does_not_call_tool_twice(monkeypatch):
    import tools.vision_tools as vt

    calls = []

    async def fake_analyze(image_url, full_prompt, model, task_id=None, region=None):
        calls.append(image_url)
        return _vision_result()

    monkeypatch.setattr(vt, "_should_use_native_vision_fast_path", lambda: False)
    monkeypatch.setattr(vt, "_configured_aux_model", lambda *a, **k: "vision-model")
    monkeypatch.setattr(vt, "vision_analyze_tool", fake_analyze)

    args = {"image_url": "https://example.com/h.png", "question": "What?"}
    first = asyncio.run(vt._handle_vision_analyze(args, task_id="t-vis"))
    second = asyncio.run(vt._handle_vision_analyze(args, task_id="t-vis"))
    assert len(calls) == 1
    assert json.loads(first)["success"] is True
    stub = json.loads(second)
    assert stub["dedup"] is True and stub["content_returned"] is False


def test_video_repeat_stub_and_handler_short_circuit(monkeypatch):
    import tools.vision_tools as vt

    calls = []

    async def fake_video(video_url, full_prompt, model, task_id=None):
        calls.append(video_url)
        return json.dumps({"success": True, "analysis": "A clip of waves."})

    monkeypatch.setattr(vt, "_configured_aux_model", lambda *a, **k: "video-model")
    monkeypatch.setattr(vt, "video_analyze_tool", fake_video)

    args = {"video_url": "https://example.com/v.mp4", "question": "What happens?"}
    first = asyncio.run(vt._handle_video_analyze(args, task_id="t-vid"))
    second = asyncio.run(vt._handle_video_analyze(args, task_id="t-vid"))
    assert len(calls) == 1
    assert json.loads(first)["success"] is True
    assert json.loads(second)["dedup"] is True

def test_vision_native_path_stub_returns_text_and_skips_native_call(monkeypatch):
    import tools.vision_tools as vt

    calls = []

    async def fake_native(image_url, question, task_id=None, region=None):
        calls.append(image_url)
        return {"_multimodal": True, "content": [{"type": "text", "text": "Image loaded"}],
                "text_summary": "Image attached natively."}

    monkeypatch.setattr(vt, "_should_use_native_vision_fast_path", lambda: True)
    monkeypatch.setattr(vt, "_vision_analyze_native", fake_native)

    args = {"image_url": "https://example.com/native.png", "question": "What?"}
    first = asyncio.run(vt._handle_vision_analyze(args, task_id="t-native"))
    second = asyncio.run(vt._handle_vision_analyze(args, task_id="t-native"))
    assert isinstance(first, dict) and first.get("_multimodal") is True
    assert len(calls) == 1
    stub = json.loads(second)
    assert stub["dedup"] is True and stub["tool"] == "vision_analyze"


def test_vision_handler_does_not_record_errors(monkeypatch):
    import tools.vision_tools as vt

    calls = []

    async def failing_analyze(image_url, full_prompt, model, task_id=None, region=None):
        calls.append(image_url)
        return json.dumps({"success": False, "error": "vision backend unavailable"})

    monkeypatch.setattr(vt, "_should_use_native_vision_fast_path", lambda: False)
    monkeypatch.setattr(vt, "_configured_aux_model", lambda *a, **k: "vision-model")
    monkeypatch.setattr(vt, "vision_analyze_tool", failing_analyze)

    args = {"image_url": "https://example.com/fail.png", "question": "What?"}
    for _ in range(2):
        result = json.loads(asyncio.run(vt._handle_vision_analyze(args, task_id="t-fail")))
        assert result["success"] is False
    assert len(calls) == 2

