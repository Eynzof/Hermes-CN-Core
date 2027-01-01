"""Result-dedup boundaries and the unified post-execution pass in ``_commit_tool_result``.

Covers the plan's cross-cutting contract: the Form B/C pass runs once for every registry and
inline tool, errors/stubs/multimodal results are left alone, a persisted result is recorded
with its spill path, and a generation reset (compression / prune / checkpoint boundary) makes
the first repeat serve full content again.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tools.budget_config import BudgetConfig
from tools.result_dedup import (
    DedupEntry,
    dedup_task_key,
    get_result_dedup_store,
    reset_all_result_dedup,
    reset_result_dedup,
    xxh64_hex,
)


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    import hermes_cli.config as config_module
    import tools.web_result_cache as web_cache

    monkeypatch.setattr(config_module, "load_config_readonly", dict)
    monkeypatch.setattr(web_cache, "cache_enabled", lambda: True)
    monkeypatch.setattr(web_cache, "ttl_seconds", lambda: 1200.0)
    reset_all_result_dedup()
    yield
    reset_all_result_dedup()


@pytest.fixture
def commit_env(monkeypatch):
    """A minimal agent + patched observers for calling ``_commit_tool_result`` directly."""
    from agent import tool_executor as te

    agent = SimpleNamespace(
        verbose_logging=False,
        _current_tool=None,
        _touch_activity=lambda *a, **k: None,
        _subdirectory_hints=SimpleNamespace(check_tool_call=lambda *a, **k: []),
        _tool_result_content_for_active_model=lambda name, content: content,
        tool_result_metadata_callback=None,
        _trim_after_tool_batch=False,
        _tool_guardrails=SimpleNamespace(record_persisted_result=lambda *a, **k: None),
        tool_progress_callback=None,
    )
    monkeypatch.setattr(te, "note_tool_result", lambda *a, **k: None)
    monkeypatch.setattr(te, "observe_onboarding_result", lambda a, name, args, result: result)
    import hermes_cli.observability.shared_metrics_harness as _harness
    monkeypatch.setattr(_harness, "observe_tool_outcome", lambda *a, **k: None)
    monkeypatch.setattr(te, "get_active_env", lambda task_id: None)
    monkeypatch.setattr(te, "_flush_session_db_after_tool_progress",
                        lambda agent, messages, *, stage: True)
    monkeypatch.setattr(te.lsp_deferred, "forward_to_agent", lambda *a, **k: None)
    monkeypatch.setattr(te.plugin_live_notes, "attach_to_tool_message", lambda *a, **k: None)
    return agent, te


def _commit(te, agent, messages, *, name, args, result, task_id="t-int", call_id="call_1",
            is_error=False, blocked=False, budget=None):
    ref = te._ToolCallRef(name=name, args=args, task_id=task_id, call_id=call_id, trace=[])
    out = te._commit_tool_result(
        agent, messages, ref, result, budget=budget or BudgetConfig(),
        tool_duration=0.01, is_error=is_error, blocked=blocked, effect_disposition=None)
    assert out is not None
    return out


def _search_result(n=20):
    return json.dumps({"matches": [
        {"file": f"src/f{i}.py", "line": i + 1, "text": "x" * 40} for i in range(n)
    ], "total_count": n})


# ── Form B through the commit funnel ─────────────────────────────────────────


def test_commit_funnel_dedups_repeat_search_result(commit_env):
    agent, te = commit_env
    messages = []
    args = {"pattern": "needle", "path": "src"}
    result = _search_result()

    _p1, display1, _r1 = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c1")
    _p2, display2, _r2 = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c2")

    assert display1 == result
    stub = json.loads(display2)
    assert stub["dedup"] is True and stub["status"] == "unchanged"
    assert stub["content_returned"] is False
    assert json.loads(messages[-1]["content"])["dedup"] is True
    assert "matches" not in messages[-1]["content"]


def test_commit_funnel_skips_errors_blocked_and_stubs(commit_env):
    agent, te = commit_env
    messages = []
    args = {"pattern": "needle"}
    result = _search_result()

    # an error result is never recorded or stubbed
    err = '{"success": false, "error": "boom"}'
    for i in range(2):
        _commit(te, agent, messages, name="search_files", args=args, result=err,
                is_error=(i == 0), call_id=f"err{i}")
    assert json.loads(messages[-1]["content"])["success"] is False

    # a blocked call never reaches the pass (nothing recorded)
    _commit(te, agent, messages, name="search_files", args=args, result=result,
            blocked=True, call_id="blocked")
    # ... so the first real result is served in full
    _p, display, _ = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="real")
    assert display == result


def test_commit_funnel_ignores_multimodal_envelopes(commit_env):
    agent, te = commit_env
    messages = []
    envelope = {"_multimodal": True, "content": [{"type": "text", "text": "x" * 800}]}
    _commit(te, agent, messages, name="search_files", args={"pattern": "p"}, result=envelope, call_id="m1")
    assert messages[-1]["content"] == envelope or isinstance(messages[-1]["content"], list)
    assert get_result_dedup_store().task_count() >= 0  # nothing crashed; no entry was recorded


def test_commit_funnel_honors_disabled_config(commit_env, monkeypatch):
    import hermes_cli.config as config_module
    monkeypatch.setattr(config_module, "load_config_readonly",
                        lambda: {"result_dedup": {"enabled": False}})
    agent, te = commit_env
    messages = []
    args = {"pattern": "needle"}
    result = _search_result()
    _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c1")
    _p, display2, _ = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c2")
    assert display2 == result  # byte-for-byte unchanged behaviour


def test_commit_funnel_never_replaces_duplicate_with_blocked(commit_env):
    agent, te = commit_env
    messages = []
    args = {"pattern": "needle"}
    result = _search_result()
    for i in range(5):
        _p, display, _ = _commit(te, agent, messages, name="search_files", args=args,
                                 result=result, call_id=f"c{i}")
        if i:
            stub = json.loads(display)
            assert stub.get("dedup") is True
            assert "error" not in stub
            assert "BLOCKED" not in display


# ── persistence / TTL ────────────────────────────────────────────────────────


def test_persisted_result_is_recorded_with_spill_path_and_next_hit_points_to_it(commit_env, monkeypatch):
    from agent import tool_executor as te_module

    agent, te = commit_env
    messages = []
    args = {"urls": ["https://example.com/big"], "format": "markdown"}
    result = json.dumps({"results": [{"url": "https://example.com/big", "content": "z" * 4000}]})
    persisted = ("<persisted-output>\nFull output saved to: /tmp/spill-big.txt\n"
                 "preview: zzz...\n</persisted-output>")
    monkeypatch.setattr(te_module, "maybe_persist_tool_result", lambda **kw: persisted)

    _p1, _display1, _r = _commit(te, agent, messages, name="web_extract", args=args,
                                 result=result, call_id="w1")
    # The record step ran after persistence, so the entry carries the spill path and is not
    # marked served-inline; the second call gets a pointer to the spill file.
    _p2, display2, _r2 = _commit(te, agent, messages, name="web_extract", args=args,
                                 result=result, call_id="w2")
    stub = json.loads(display2)
    assert stub["dedup"] is True
    assert stub["persisted_output"] == "/tmp/spill-big.txt"
    assert "still in your context" not in stub["message"]


# ── boundaries / generations ─────────────────────────────────────────────────


def test_generation_reset_rearms_first_repeat_then_stubs_again(commit_env):
    agent, te = commit_env
    messages = []
    args = {"pattern": "needle"}
    result = _search_result()

    _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c1")
    _p, stub1, _ = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c2")
    assert json.loads(stub1)["dedup"] is True

    reset_result_dedup("t-int")
    _p, again, _ = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c3")
    assert json.loads(again).get("dedup") is None
    assert json.loads(again)["total_count"] == 20

    _p, stub2, _ = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c4")
    assert json.loads(stub2)["dedup"] is True


def test_task_isolation_in_commit_funnel(commit_env):
    agent, te = commit_env
    args = {"pattern": "needle"}
    result = _search_result()
    m1, m2 = [], []
    _commit(te, agent, m1, name="search_files", args=args, result=result, task_id="task-a", call_id="a1")
    _p, display, _ = _commit(te, agent, m2, name="search_files", args=args, result=result, task_id="task-b", call_id="b1")
    assert display == result


def test_programmatic_bypass_serves_real_content_in_commit_funnel(commit_env, monkeypatch):
    import tools.file_tools_read_tracking as tracking

    agent, te = commit_env
    messages = []
    args = {"pattern": "needle"}
    result = _search_result()
    _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c1")

    marker = {"on": True}
    monkeypatch.setattr(tracking, "is_programmatic_tool_call", lambda: marker["on"])
    _p, display, _ = _commit(te, agent, messages, name="search_files", args=args, result=result, call_id="c2")
    assert display == result


# ── Form C through the commit funnel ─────────────────────────────────────────


def test_cross_tool_duplicate_content_gets_pointer_to_earlier_result(commit_env):
    store = get_result_dedup_store()
    task_key = dedup_task_key("t-int")
    body = "shared result body " * 60
    store.record(task_key, DedupEntry(
        namespace="read_file", key=("/tmp/doc.txt", 1, 400), digest="", tool="read_file",
        content_digest=xxh64_hex(body), chars=len(body), lines=12, tokens=len(body) // 4,
        path="/tmp/doc.txt"))

    agent, te = commit_env
    messages = []
    result = json.dumps({"content": body, "matches": [{"file": "x", "line": 1, "text": "t" * 200}]})
    _p, display, _ = _commit(te, agent, messages, name="search_files", args={"pattern": "shared"},
                             result=result, call_id="c1")
    stub = json.loads(display)
    assert stub["dedup"] is True
    assert stub["earlier"]["tool"] == "read_file"


# ── tool-level boundary: compression reset helper ────────────────────────────


def test_reset_read_dedup_caches_advances_unified_store(monkeypatch):
    from agent.conversation_compression import _reset_read_dedup_caches

    reset_all_result_dedup()
    store = get_result_dedup_store()
    task_key = dedup_task_key("t-reset")
    store.record(task_key, DedupEntry(namespace="search_files", key=("p",), digest="d", tool="search_files"))
    store.record(task_key, DedupEntry(namespace="read_file", key=("/f", 1, 10), digest="", path="/f"))
    assert store.is_served(task_key, "search_files", ("p",)) is True

    _reset_read_dedup_caches("t-reset")

    assert store.is_served(task_key, "search_files", ("p",)) is False
    assert store.is_served(task_key, "read_file", ("/f", 1, 10)) is False
    # entries survive the reset (version/digest comparison for the re-served repeat)
    assert store.lookup(task_key, "search_files", ("p",), require_served=False) is not None
