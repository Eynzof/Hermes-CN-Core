"""Semantic AX diff engine + post-action diff wiring (P-078)."""
from __future__ import annotations

import json

from tools.computer_use import ax_diff
from tools.computer_use.backend import ActionResult, CaptureResult, UIElement


def test_diff_added_removed_changed_cap_and_empty():
    prev = {"e1": 'label "Old Title"', "e42": 'button "Loading..."', "e5": 'button "Same"'}
    cur = {"e1": 'label "New Title"', "e98": 'entry "User ID" [actions=[activate]]', "e5": 'button "Same"'}
    out = ax_diff.diff(prev, cur, max_lines=50)
    assert out.splitlines() == [
        '~ e1: label "Old Title" -> "New Title"',
        '+ e98 entry "User ID" [actions=[activate]]',
        '- e42 button "Loading..."',
    ]
    capped = ax_diff.diff({f"e{i}": f'button "b{i}"' for i in range(10)},
                          {f"e{i}": f'button "c{i}"' for i in range(10)}, max_lines=3)
    assert "7 more changes truncated" in capped
    assert ax_diff.diff({}, {}) == ""
    same = {"e1": 'button "Save"'}
    assert ax_diff.diff(same, same) == ""


def test_signature_and_map_from_elements():
    el = UIElement(index=3, role="AXButton", label="Save", bounds=(1, 2, 3, 4),
                   attributes={"disabled": True})
    assert ax_diff.ref_of(el) == "e3"
    sig = ax_diff.signature(el)
    assert 'AXButton "Save"' in sig and "[disabled]" in sig
    mapping = ax_diff.map_from_elements([el])
    assert mapping == {"e3": sig}


class _FakeBackend:
    def __init__(self):
        self._last_target = {"pid": 1, "window_id": 2}
        self._last_app = "Demo"
        self.captures = []
        self.clicks = []
        self.waits = 0

    def capture(self, mode="som", app=None, pid=None, window_id=None):
        self.captures.append(mode)
        if mode == "ax":
            return CaptureResult(mode="ax", width=100, height=100, elements=[
                UIElement(index=1, role="AXButton", label="Done", bounds=(0, 0, 10, 10), pid=1, window_id=2)])
        return CaptureResult(mode="som", width=100, height=100, elements=[
            UIElement(index=1, role="AXButton", label="Save", bounds=(0, 0, 10, 10), pid=1, window_id=2)])

    def click(self, **kw):
        self.clicks.append(kw)
        return ActionResult(ok=True, action="click", effect="confirmed")

    def wait(self, seconds):
        self.waits += 1
        return ActionResult(ok=True, action="wait", effect="confirmed")


def _clear_state():
    from tools.computer_use import tool as cu_tool
    cu_tool._clear_session_ax_state()


def test_mutating_action_attaches_diff_and_captures_ax_only(monkeypatch):
    from tools.computer_use import tool as cu_tool

    _clear_state()
    monkeypatch.setattr(cu_tool, "_cu_config_value", lambda key, default: default)
    backend = _FakeBackend()
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="s1")
    assert backend.captures == ["som"]
    out = json.loads(cu_tool._dispatch(backend, "click", {"element": 1}, session_id="s1"))
    assert out["diff"].startswith('~ e1: AXButton "Save" -> "Done"')
    assert backend.captures == ["som", "ax"]  # extra capture is mode=ax only (no screenshot)
    assert len(backend.clicks) == 1
    _clear_state()


def test_semantic_diff_false_and_wait_skip_extra_capture(monkeypatch):
    from tools.computer_use import tool as cu_tool

    _clear_state()
    backend = _FakeBackend()
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="s2")
    monkeypatch.setattr(cu_tool, "_cu_config_value",
                        lambda key, default: False if key == "semantic_diff" else default)
    out = json.loads(cu_tool._dispatch(backend, "click", {"element": 1}, session_id="s2"))
    assert "diff" not in out
    assert backend.captures == ["som"]

    monkeypatch.setattr(cu_tool, "_cu_config_value", lambda key, default: default)
    out_wait = json.loads(cu_tool._dispatch(backend, "wait", {"seconds": 0}, session_id="s2"))
    assert "diff" not in out_wait
    assert backend.captures == ["som"]  # wait never triggers the extra AX capture
    _clear_state()
