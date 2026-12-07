"""P-096: gateway ``turn.phase`` events and tool.start ``description``."""
from tui_gateway import server


def _capture(monkeypatch):
    events = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    return events


def test_phase_callback_emits_turn_phase_with_chinese_label(monkeypatch):
    events = _capture(monkeypatch)
    cb = server._phase_callback("s1")
    cb("connecting", {"model": "m"})
    cb("waiting_first_token", {})
    cb("retrying", {"attempt": 2, "max_attempts": 3, "retry_in_s": 4.5, "reason": "APITimeoutError"})
    cb("rate_limited", {"attempt": 1, "retry_in_s": 30.0, "reason": "Rate limited"})

    assert [e[0] for e in events] == ["turn.phase"] * 4
    texts = [e[2]["text"] for e in events]
    assert texts[0] == "连接模型中"
    assert texts[1] == "等待首个 token"
    assert texts[2] == "重试第 2 次（APITimeoutError），4.5 秒后"
    assert texts[3] == "被限流，30 秒后重试"
    assert events[0][2]["phase"] == "connecting"
    assert events[0][2]["model"] == "m"
    assert isinstance(events[0][2]["at"], float)


def test_phase_callback_never_raises(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("transport gone")

    monkeypatch.setattr(server, "_emit", boom)
    server._phase_callback("s1")("connecting", None)


def test_compaction_status_also_emits_turn_phase(monkeypatch):
    events = _capture(monkeypatch)
    # [CN-fork] P-096 on v0.23.6: the producer's callback re-tags a marked lifecycle line
    # (agent.conversation_compression.compaction_status_kind) before _status_update sees it.
    server._status_update("s1", "compacting", "compressing context")
    assert events[0][0] == "status.update" and events[0][2]["kind"] == "compacting"
    assert events[1][0] == "turn.phase"
    assert events[1][2]["phase"] == "compacting"
    assert events[1][2]["text"] == "上下文压缩中"


def test_plain_status_does_not_emit_turn_phase(monkeypatch):
    events = _capture(monkeypatch)
    server._status_update("s1", "warn", "something")
    assert [e[0] for e in events] == ["status.update"]


def test_tool_description_prefers_model_supplied():
    assert server._tool_description("mcp_x", {"description": "  列出  仓库\n分支 "}) == "列出 仓库 分支"


def test_tool_description_derived_for_builtins():
    assert server._tool_description("terminal", {"command": "pnpm test\necho done"}) == "运行 pnpm test"
    assert server._tool_description("read_file", {"path": "/a/b/c.py"}) == "读取 c.py"
    assert server._tool_description("patch", {"path": "C:\\x\\y.ts"}) == "修改 y.ts"
    assert server._tool_description("web_search", {"query": "hermes"}) == "搜索网页：hermes"
    assert server._tool_description("web_extract", {"urls": ["https://a.example"]}) == "读取网页 https://a.example"
    assert server._tool_description("unknown_tool", {"x": 1}) == ""
    assert server._tool_description("terminal", None) == ""
    long = server._tool_description("terminal", {"command": "x" * 200})
    assert len(long) <= len("运行 ") + 60 and long.endswith("…")


def test_tool_start_payload_carries_description(monkeypatch):
    events = _capture(monkeypatch)
    monkeypatch.setitem(
        server._sessions, "desc-test", {"tool_progress_mode": "all", "tool_started_at": {}}
    )
    server._on_tool_start("desc-test", "tool-1", "terminal", {"command": "pnpm test"})
    start = next(e for e in events if e[0] == "tool.start")[2]
    assert start["description"] == "运行 pnpm test"


def test_tool_start_omits_empty_description(monkeypatch):
    events = _capture(monkeypatch)
    monkeypatch.setitem(
        server._sessions, "desc-test2", {"tool_progress_mode": "all", "tool_started_at": {}}
    )
    server._on_tool_start("desc-test2", "tool-2", "terminal", {})
    start = next(e for e in events if e[0] == "tool.start")[2]
    assert "description" not in start
