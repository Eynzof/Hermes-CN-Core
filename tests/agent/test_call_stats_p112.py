"""[CN-fork] P-112: per-API-call stats (TTFT, stream drops, error class)."""

import threading
import types

from agent import call_stats
from tui_gateway import server


def _agent():
    a = types.SimpleNamespace(
        provider="custom:relay", model="claude-sonnet-4-5", base_url="https://api.relay.example/v1",
        api_mode="chat_completions",
        session_input_tokens=0, session_output_tokens=0, session_total_tokens=0,
        session_cache_read_tokens=0, session_cache_write_tokens=0,
        session_reasoning_tokens=0, session_api_calls=0,
    )
    call_stats.reset_turn(a)
    return a


def test_success_records_ttft_duration_and_output_tokens():
    a = _agent()
    call_stats.note_first_chunk(a, 100.4)
    call_stats.note_first_chunk(a, 100.9)  # later chunks don't move TTFT
    call_stats.record_call(a, ok=True, started_at=100.0, ended_at=102.0, output_tokens=120, finish_reason="stop")
    [c] = call_stats.turn_calls(a)
    assert c == {"ok": True, "duration_ms": 2000, "ttft_ms": 400, "stream_drops": 0,
                 "output_tokens": 120, "finish_reason": "stop"}


def test_stream_drop_counts_and_remeasures_ttft_from_call_start():
    a = _agent()
    call_stats.note_first_chunk(a, 10.5)
    call_stats.note_stream_drop(a)
    call_stats.note_first_chunk(a, 13.0)
    call_stats.record_call(a, ok=True, started_at=10.0, ended_at=15.0)
    [c] = call_stats.turn_calls(a)
    assert c["stream_drops"] == 1 and c["ttft_ms"] == 3000


def test_failure_keeps_only_reason_and_status():
    a = _agent()
    call_stats.record_call(a, ok=False, started_at=1.0, ended_at=31.0, reason="timeout", status_code=None)
    call_stats.record_call(a, ok=False, started_at=40.0, ended_at=41.0, reason="rate_limit", status_code=429)
    calls = call_stats.turn_calls(a)
    assert [c["reason"] for c in calls] == ["timeout", "rate_limit"]
    assert calls[1]["status_code"] == 429 and calls[0]["ttft_ms"] is None
    assert all(set(c) <= {"ok", "duration_ms", "ttft_ms", "stream_drops", "reason", "status_code"} for c in calls)


def test_non_streamed_call_has_no_ttft_and_counters_reset_per_call():
    a = _agent()
    call_stats.note_stream_drop(a)
    call_stats.record_call(a, ok=False, started_at=1.0, ended_at=2.0, reason="server_error", status_code=502)
    call_stats.record_call(a, ok=True, started_at=3.0, ended_at=4.0)
    calls = call_stats.turn_calls(a)
    assert calls[0]["stream_drops"] == 1 and calls[1]["stream_drops"] == 0
    assert calls[1]["ttft_ms"] is None


def test_error_hook_records_even_without_plugins():
    a = types.SimpleNamespace()
    call_stats.reset_turn(a)
    from run_agent import AIAgent

    AIAgent._invoke_api_request_error_hook(
        a, task_id="t", turn_id="u", api_request_id="r", api_call_count=1, api_start_time=5.0,
        api_kwargs=None, error_type="APITimeoutError", error_message="secret prompt text",
        status_code=None, reason="timeout",
    )
    [c] = call_stats.turn_calls(a)
    assert c["ok"] is False and c["reason"] == "timeout"
    assert "secret" not in repr(c)


def test_turn_usage_ships_calls_base_url_and_resets_each_turn():
    a = _agent()
    session = {"history_lock": threading.Lock()}
    server._mark_turn_usage_baseline(session, a)
    call_stats.record_call(a, ok=True, started_at=1.0, ended_at=2.0)
    a.session_api_calls = 1
    turn = server._turn_usage(session, a)
    assert turn["base_url"] == "https://api.relay.example/v1"
    assert turn["api_mode"] == "chat_completions"
    assert len(turn["api_calls"]) == 1 and turn["calls"] == 1
    server._mark_turn_usage_baseline(session, a)
    assert "api_calls" not in server._turn_usage(session, a)
