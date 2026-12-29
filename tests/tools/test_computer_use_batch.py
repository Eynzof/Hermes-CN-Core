"""computer_use action='batch' — fail-closed multi-step action (P-078)."""
from __future__ import annotations

import json

import pytest

from tools.computer_use import tool as cu_tool
from tools.computer_use.backend import ActionResult, CaptureResult, UIElement


class _BatchBackend(cu_tool._NoopBackend):
    def __init__(self):
        super().__init__()
        self._last_target = {"pid": 1, "window_id": 2}
        self._last_app = "Demo"
        self.fail_type = False

    def click(self, **kw):
        self.calls.append(("click", kw))
        return ActionResult(ok=True, action="click", effect="confirmed")

    def type_text(self, text, **kw):
        self.calls.append(("type", {"text": text, **kw}))
        if self.fail_type:
            return ActionResult(ok=False, action="type", message="blocked input")
        return ActionResult(ok=True, action="type", effect="confirmed")

    def key(self, keys, **kw):
        self.calls.append(("key", {"keys": keys, **kw}))
        return ActionResult(ok=True, action="key", effect="confirmed")

    def wait(self, seconds):
        self.calls.append(("wait", {"seconds": seconds}))
        return ActionResult(ok=True, action="wait", effect="confirmed")

    def capture(self, mode="som", app=None, pid=None, window_id=None):
        self.calls.append(("capture", {"mode": mode}))
        return CaptureResult(mode=mode or "som", width=100, height=100, png_b64=None, elements=[
            UIElement(index=1, role="AXButton", label="Ok", bounds=(0, 0, 10, 10), pid=1, window_id=2)])


@pytest.fixture
def batch_env(monkeypatch, grant_computer_use_approvals):
    cu_tool.reset_backend_for_tests()
    backend = _BatchBackend()
    created = []

    def _new(mode):
        created.append(mode)
        return backend

    monkeypatch.setattr(cu_tool, "_new_backend", _new)
    yield backend, created
    cu_tool.reset_backend_for_tests()


def _run(args, session_id="batch-session"):
    out = cu_tool.handle_computer_use(args, session_id=session_id)
    assert isinstance(out, str)
    return json.loads(out)


def test_batch_of_two_valid_steps_executes_both(batch_env):
    backend, _ = batch_env
    out = _run({"action": "batch", "steps": [
        {"action": "click", "element": 1},
        {"action": "type", "text": "hello"},
    ]})
    assert out["completed_steps"] == 2 and out["total_steps"] == 2
    assert out["failed_at"] is None and out["reason"] is None
    assert len(out["results"]) == 2
    assert [name for name, _ in backend.calls] == ["click", "type"]


def test_blocked_step_in_position_2_blocks_whole_batch_before_step_1(batch_env):
    backend, created = batch_env
    out = _run({"action": "batch", "steps": [
        {"action": "click", "element": 1},
        {"action": "key", "keys": "cmd+shift+backspace"},
    ]})
    assert "error" in out and "step 1" in out["error"]
    assert backend.calls == [] and created == []


def test_failing_step_stops_batch_and_later_steps_do_not_run(batch_env):
    backend, _ = batch_env
    backend.fail_type = True
    out = _run({"action": "batch", "steps": [
        {"action": "click", "element": 1},
        {"action": "type", "text": "boom"},
        {"action": "click", "element": 2},
    ]})
    assert out["completed_steps"] == 1 and out["total_steps"] == 3
    assert out["failed_at"] == 1 and "blocked input" in out["reason"]
    assert [name for name, _ in backend.calls] == ["click", "type"]


def test_nested_batch_rejected(batch_env):
    out = _run({"action": "batch", "steps": [{"action": "batch", "steps": [
        {"action": "click", "element": 1}]}]})
    assert "error" in out and "nested batch" in out["error"]


def test_more_than_batch_max_steps_rejected(batch_env):
    steps = [{"action": "click", "element": 1} for _ in range(16)]
    out = _run({"action": "batch", "steps": steps})
    assert "error" in out and "max 15" in out["error"]


def test_approval_denied_runs_nothing(batch_env, monkeypatch):
    backend, created = batch_env
    monkeypatch.setattr(cu_tool, "_request_approval", lambda scope, args: (
        json.dumps({"error": "denied by user", "action": scope}) if scope == "type" else None))
    out = _run({"action": "batch", "steps": [
        {"action": "click", "element": 1},
        {"action": "type", "text": "x"},
    ]})
    assert "error" in out and "denied" in out["error"]
    assert backend.calls == [] and created == []
