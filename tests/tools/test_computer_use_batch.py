"""Behavior contracts for computer_use action='batch' — fail-closed planning, approvals, stop-on-error (P-177)."""
from __future__ import annotations

import json

import pytest

import tools.computer_use_tool  # registers 'computer_use' in tools.registry
from tests.computer_use_fakes import NoopBackend, reset_backend
from tools.computer_use import tool as cu_tool
from tools.computer_use.backend import ActionResult, CaptureResult, UIElement
from tools.registry import registry


class _BatchBackend(NoopBackend):
    def __init__(self):
        super().__init__()
        self._last_target = {"pid": 10, "window_id": 20}
        self._last_app = "Demo"
        self.fail_type = False
        self.unverified_type = False

    def click(self, **kw):
        self.calls.append(("click", kw))
        return ActionResult(ok=True, action="click", effect="confirmed")

    def type_text(self, text, **kw):
        self.calls.append(("type", {"text": text, **kw}))
        if self.fail_type:
            return ActionResult(ok=False, action="type", message="blocked input")
        if self.unverified_type:
            return ActionResult(ok=True, action="type", verified=False, message="not confirmed")
        return ActionResult(ok=True, action="type", effect="confirmed")

    def key(self, keys, **kw):
        self.calls.append(("key", {"keys": keys, **kw}))
        return ActionResult(ok=True, action="key", effect="confirmed")

    def wait(self, seconds):
        self.calls.append(("wait", {"seconds": seconds}))
        return ActionResult(ok=True, action="wait", effect="confirmed")

    def capture(self, mode="som", app=None, pid=None, window_id=None):
        self.calls.append(("capture", {"mode": mode}))
        return CaptureResult(
            mode=mode or "som",
            width=100,
            height=100,
            png_b64=None,
            elements=[
                UIElement(index=1, role="AXButton", label="Updated", bounds=(0, 0, 10, 10), pid=10, window_id=20)
            ],
        )


@pytest.fixture
def batch_env(monkeypatch, grant_computer_use_approvals):
    reset_backend()
    backend = _BatchBackend()
    created: list[str] = []

    def _new(mode):
        created.append(mode)
        return backend

    monkeypatch.setattr(cu_tool, "_new_backend", _new)
    yield backend, created
    reset_backend()


def _run(args: dict, session_id: str = "batch-session") -> dict:
    out = registry.dispatch("computer_use", args, session_id=session_id)
    assert isinstance(out, str)
    return json.loads(out)


def test_batch_executes_valid_steps_in_order(batch_env):
    backend, _ = batch_env
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1},
                {"action": "type", "text": "hello"},
            ],
        }
    )
    assert out["completed_steps"] == 2
    assert out["total_steps"] == 2
    assert out["failed_at"] is None
    assert out["reason"] is None
    assert len(out["results"]) == 2
    assert [name for name, _ in backend.calls] == ["click", "type"]


def test_unsafe_later_step_rejects_whole_batch_before_step_zero(batch_env):
    backend, created = batch_env
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1},
                {"action": "key", "keys": "cmd+shift+backspace"},
            ],
        }
    )
    assert "error" in out and "step 1" in out["error"]
    assert backend.calls == []
    assert created == []


def test_approval_denied_for_later_step_runs_nothing(batch_env, monkeypatch):
    backend, created = batch_env
    seen_scopes: list[tuple[str, str]] = []

    def fake_approval(scope: str, args: dict):
        mode = "foreground" if args.get("delivery_mode") == "foreground" else "background"
        seen_scopes.append((scope, mode))
        if scope == "type":
            return json.dumps({"error": "denied by user", "action": scope})
        return None

    monkeypatch.setattr(cu_tool, "_request_approval", fake_approval)
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1},
                {"action": "type", "text": "x"},
            ],
        }
    )
    assert "error" in out and "denied" in out["error"]
    assert ("click", "background") in seen_scopes
    assert ("type", "background") in seen_scopes
    assert backend.calls == []
    assert created == []


def test_foreground_bring_to_front_step_requests_separate_approval_up_front(batch_env, monkeypatch):
    backend, created = batch_env
    requested: list[tuple[str, str]] = []

    def fake_approval(scope: str, args: dict):
        mode = "foreground" if args.get("delivery_mode") == "foreground" else "background"
        requested.append((scope, mode))
        if scope == "bring_to_front":
            return json.dumps({"error": "bring_to_front denied", "action": scope})
        return None

    monkeypatch.setattr(cu_tool, "_request_approval", fake_approval)
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1},
                {"action": "click", "element": 2, "delivery_mode": "foreground", "bring_to_front": True},
            ],
        }
    )
    assert "error" in out and "bring_to_front" in out["error"]
    assert ("bring_to_front", "foreground") in requested
    assert backend.calls == []
    assert created == []


def test_failing_step_stops_batch_immediately(batch_env):
    backend, _ = batch_env
    backend.fail_type = True
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1},
                {"action": "type", "text": "boom"},
                {"action": "click", "element": 2},
            ],
        }
    )
    assert out["completed_steps"] == 1
    assert out["total_steps"] == 3
    assert out["failed_at"] == 1
    assert "blocked input" in out["reason"]
    assert [name for name, _ in backend.calls] == ["click", "type"]


def test_unverified_step_stops_batch_immediately(batch_env):
    backend, _ = batch_env
    backend.unverified_type = True
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1},
                {"action": "type", "text": "uncertain"},
                {"action": "click", "element": 2},
            ],
        }
    )
    assert out["completed_steps"] == 1
    assert out["failed_at"] == 1
    assert [name for name, _ in backend.calls] == ["click", "type"]


def test_batch_rejects_nested_empty_and_over_limit(batch_env):
    nested = _run({"action": "batch", "steps": [{"action": "batch", "steps": [{"action": "click", "element": 1}]}]})
    assert "error" in nested and "nested batch" in nested["error"]

    empty = _run({"action": "batch", "steps": []})
    assert "error" in empty

    over = _run({"action": "batch", "steps": [{"action": "click", "element": 1} for _ in range(16)]})
    assert "error" in over and "max 15" in over["error"]


def test_batch_enforces_input_target_id_guard_per_step(batch_env):
    backend, _ = batch_env
    out = _run(
        {
            "action": "batch",
            "steps": [
                {"action": "click", "element": 1, "window_id": 999},
                {"action": "click", "element": 2},
            ],
        }
    )
    assert out["completed_steps"] == 0
    assert out["failed_at"] == 0
    assert "input_target_mismatch" in out["results"][0]
    assert backend.calls == []
