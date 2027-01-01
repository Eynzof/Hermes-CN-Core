"""Unit tests for the unified cross-turn result-dedup store and primitives (P-110)."""

from __future__ import annotations

import json
import time

import pytest

from tools.result_dedup import (
    DedupCallContext,
    DedupEntry,
    ResultDedupStore,
    bypass_reason,
    dedup_task_key,
    default_stub_payload,
    get_result_dedup_store,
    is_dedup_stub,
    is_error_result,
    load_result_dedup_config,
    parse_result_object,
    reset_all_result_dedup,
    reset_result_dedup,
    split_json_result,
    xxh64_hex,
)
from tools.result_dedup_policies import POLICY_BY_TOOL, SearchFilesPolicy


@pytest.fixture(autouse=True)
def _clean_store():
    reset_all_result_dedup()
    yield
    reset_all_result_dedup()


def _entry(namespace="ns", key=("k",), digest="d", **kw):
    kw.setdefault("tool", namespace)
    return DedupEntry(namespace=namespace, key=key, digest=digest, **kw)


# ── store ────────────────────────────────────────────────────────────────────


def test_record_lookup_assigns_seq_and_counts_hits():
    store = ResultDedupStore()
    first = store.record("t1", _entry(key=("a",)))
    second = store.record("t1", _entry(key=("b",)))
    assert (first.seq, second.seq) == (1, 2)
    found = store.lookup("t1", "ns", ("a",))
    assert found is first
    assert store.bump_hits("t1", "ns", ("a",)) == 1
    assert store.hits("t1", "ns", ("a",)) == 1
    assert store.add_saved_tokens("t1", 40) == 40
    assert store.saved_tokens("t1") == 40
    assert store.is_served("t1", "ns", ("a",)) is True


def test_record_replaces_same_key_and_clears_old_digest():
    store = ResultDedupStore()
    store.record("t1", _entry(key=("a",), digest="old", content_digest="c-old"))
    store.record("t1", _entry(key=("a",), digest="new", content_digest="c-new"))
    assert len(store.served_entries("t1", "ns")) == 1
    assert store.lookup_content("t1", "c-old") is None
    assert store.lookup_content("t1", "c-new") is not None


def test_generation_reset_keeps_entries_but_requires_a_fresh_serving():
    store = ResultDedupStore()
    store.record("t1", _entry(key=("a",)))
    assert store.lookup("t1", "ns", ("a",)) is not None
    assert store.reset("t1") == 1
    # entry survives (so a returning version/digest can still be compared) but is not served
    assert store.lookup("t1", "ns", ("a",)) is None
    assert store.is_served("t1", "ns", ("a",)) is False
    assert store.served_entries("t1", "ns") == []
    assert store.reset("t1") == 2


def test_generation_reset_all_tasks_and_isolation():
    store = ResultDedupStore()
    store.record("t1", _entry(key=("a",)))
    store.record("t2", _entry(key=("a",)))
    store.reset()
    assert store.is_served("t1", "ns", ("a",)) is False
    assert store.is_served("t2", "ns", ("a",)) is False


def test_lookup_content_is_cross_namespace_and_generation_bound():
    store = ResultDedupStore()
    store.record("t1", _entry(namespace="read_file", key=("f",), content_digest="same"))
    found = store.lookup_content("t1", "same", exclude_namespace="search_files")
    assert found is not None and found.namespace == "read_file"
    assert store.lookup_content("t1", "same", exclude_namespace="read_file") is None
    store.reset("t1")
    assert store.lookup_content("t1", "same") is None


def test_lookup_content_accepts_persisted_entries():
    store = ResultDedupStore()
    store.record("t1", _entry(namespace="web_extract", key=("u",), content_digest="c",
                              persisted_path="/tmp/spill.txt"), mark_served=False)
    found = store.lookup_content("t1", "c", exclude_namespace="search_files")
    assert found is not None and found.persisted_path == "/tmp/spill.txt"


def test_ttl_expiry_drops_entry():
    store = ResultDedupStore()
    store.record("t1", _entry(key=("a",)))
    assert store.lookup("t1", "ns", ("a",), ttl_s=60) is not None
    # age the entry artificially
    store.lookup("t1", "ns", ("a",)).created_at = time.time() - 120
    assert store.lookup("t1", "ns", ("a",), ttl_s=60) is None
    assert store.is_served("t1", "ns", ("a",)) is False


def test_invalidate_path_namespace_and_key():
    store = ResultDedupStore()
    store.record("t1", _entry(namespace="read_file", key=("/f", 1, 10), path="/f"))
    store.record("t1", _entry(namespace="vision_analyze", key=("/f", "q"), path="/f"))
    store.record("t1", _entry(namespace="skills_list", key=("",)))
    store.invalidate_path("t1", "/f")
    assert store.is_served("t1", "read_file", ("/f", 1, 10)) is False
    assert store.is_served("t1", "vision_analyze", ("/f", "q")) is False
    assert store.is_served("t1", "skills_list", ("",)) is True
    store.invalidate_namespace("t1", "skills_list")
    assert store.is_served("t1", "skills_list", ("",)) is False
    store.record("t1", _entry(namespace="ns", key=("x",)))
    store.invalidate_key("t1", "ns", ("x",))
    assert store.is_served("t1", "ns", ("x",)) is False


def test_forget_task_and_task_lru_cap():
    store = ResultDedupStore(max_tasks=2)
    for t in ("t1", "t2", "t3"):
        store.record(t, _entry(key=("a",)))
    assert store.task_count() == 2
    assert store.is_served("t1", "ns", ("a",)) is False  # oldest evicted
    assert store.is_served("t3", "ns", ("a",)) is True
    store.forget("t3")
    assert store.task_count() == 1


def test_namespace_cap_evicts_oldest_batch():
    store = ResultDedupStore(namespace_cap=4, evict_batch=2)
    for i in range(6):
        store.record("t1", _entry(key=(i,)))
    served = {e.key for e in store.served_entries("t1", "ns")}
    assert len(served) <= 4
    assert (0,) not in served and (1,) not in served
    assert (5,) in served


# ── task key / config / bypass ───────────────────────────────────────────────


def test_dedup_task_key_requires_task_id_and_is_plain_without_sandbox():
    assert dedup_task_key(None) is None
    assert dedup_task_key("") is None
    assert dedup_task_key("default") == "default"


def test_config_defaults_and_tool_overrides(monkeypatch):
    import hermes_cli.config as config_module

    monkeypatch.setattr(config_module, "load_config_readonly", dict)
    cfg = load_result_dedup_config()
    assert cfg.enabled is True
    assert cfg.min_tokens == 120
    assert cfg.vision_ttl_minutes == 30.0
    assert cfg.cross_tool is True

    monkeypatch.setattr(config_module, "load_config_readonly", lambda: {
        "result_dedup": {
            "enabled": False, "min_tokens": 42, "vision_ttl_minutes": 5,
            "cross_tool": False, "tools": {"search_files": {"enabled": False, "min_tokens": 300}},
        }
    })
    cfg = load_result_dedup_config()
    assert cfg.enabled is False
    assert cfg.min_tokens == 42
    assert cfg.vision_ttl_minutes == 5.0
    assert cfg.cross_tool is False
    tool = cfg.tool("search_files")
    assert tool.enabled is False and tool.min_tokens == 300
    assert cfg.tool("other").enabled is True


def test_bypass_reason_reports_review_and_programmatic(monkeypatch):
    import tools.skill_provenance as provenance
    import tools.file_tools_read_tracking as tracking

    monkeypatch.setattr(provenance, "is_background_review", lambda: False)
    monkeypatch.setattr(tracking, "is_programmatic_tool_call", lambda: False)
    assert bypass_reason() is None

    monkeypatch.setattr(provenance, "is_background_review", lambda: True)
    assert bypass_reason() == "background_review"
    monkeypatch.setattr(provenance, "is_background_review", lambda: False)
    monkeypatch.setattr(tracking, "is_programmatic_tool_call", lambda: True)
    assert bypass_reason() == "programmatic"


# ── result inspection helpers ────────────────────────────────────────────────


def test_split_json_result_separates_trailing_notices():
    body = '{"matches": []}'
    body_text, trailer = split_json_result(body + "<system-reminder>hi</system-reminder>")
    assert body_text == body
    assert trailer == "<system-reminder>hi</system-reminder>"
    assert parse_result_object(body + "<system-reminder>hi</system-reminder>") == {"matches": []}
    assert split_json_result("plain text") == ("", "plain text")


def test_is_error_result_excludes_error_and_refusal_payloads():
    assert is_error_result('{"success": false, "error": "x"}') is True
    assert is_error_result('{"error": "boom"}') is True
    assert is_error_result('{"guardrail_refusal": true, "error": "BLOCKED"}') is True
    assert is_error_result('{"blocked_by_policy": true}') is True
    assert is_error_result("Error executing tool 'x': boom") is True
    assert is_error_result('{"matches": [{"file": "a"}]}') is False
    assert is_error_result('{"success": true, "analysis": "ok"}') is False


def test_is_dedup_stub_detects_pointer_json():
    assert is_dedup_stub('{"dedup": true, "content_returned": false, "status": "unchanged"}') is True
    assert is_dedup_stub('{"matches": []}') is False


def test_default_stub_payload_is_actionable_json_without_hashes():
    policy = SearchFilesPolicy()
    store = ResultDedupStore()
    entry = store.record("t1", DedupEntry(
        namespace="search_files", key=("p",), digest="digest-not-for-output", tool="search_files",
        lines=12, chars=900, tokens=225, seq=0))
    ctx = DedupCallContext(tool_name="search_files", args={"pattern": "p"}, task_id="t1")
    stub = json.loads(default_stub_payload(policy, ctx, entry, saved_chars=900))
    assert stub["status"] == "unchanged"
    assert stub["dedup"] is True and stub["content_returned"] is False
    assert stub["earlier"] == {"tool": "search_files", "seq": entry.seq, "lines": 12, "chars": 900}
    assert stub["saved_chars"] == 900
    assert "digest-not-for-output" not in json.dumps(stub)
    assert "hint" in stub and "message" in stub
    assert "persisted_output" not in stub


def test_default_stub_payload_points_at_persisted_output():
    policy = SearchFilesPolicy()
    store = ResultDedupStore()
    entry = store.record("t1", DedupEntry(
        namespace="web_extract", key=("u",), digest="d", tool="web_extract", chars=5000,
        persisted_path="/tmp/spill.txt"), mark_served=False)
    ctx = DedupCallContext(tool_name="web_extract", args={}, task_id="t1")
    stub = json.loads(default_stub_payload(policy, ctx, entry, persisted_path="/tmp/spill.txt"))
    assert stub["persisted_output"] == "/tmp/spill.txt"
    assert "/tmp/spill.txt" in stub["message"]


def test_policy_table_maps_every_fingerprint_tool():
    for tool, policy in POLICY_BY_TOOL.items():
        assert tool in policy.tool_names
        assert policy.form == "fingerprint"


def test_xxh64_hex_is_stable():
    assert xxh64_hex("abc") == xxh64_hex("abc")
    assert xxh64_hex("abc") != xxh64_hex("abd")


def test_module_singleton_helpers_round_trip():
    store = get_result_dedup_store()
    store.record("task-singleton", _entry(key=("k",)))
    assert store.is_served("task-singleton", "ns", ("k",)) is True
    reset_result_dedup("task-singleton")
    assert store.is_served("task-singleton", "ns", ("k",)) is False
    reset_all_result_dedup()
    assert store.task_count() == 0
