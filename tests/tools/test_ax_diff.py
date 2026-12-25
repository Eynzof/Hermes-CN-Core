"""Behavior contracts for computer_use semantic AX diff engine and config wiring (P-177)."""
from __future__ import annotations

import json
from pathlib import Path

from tools.computer_use import ax_diff
from tools.computer_use import tool as cu_tool
from tools.computer_use.backend import ActionResult, CaptureResult, UIElement


def test_diff_added_removed_changed_natural_sort_cap_and_empty():
    prev = {
        "e1": 'label "Old Title"',
        "e2": 'button "Two"',
        "e10": 'button "Ten"',
        "e42": 'button "Loading..."',
        "e5": 'button "Same"',
    }
    cur = {
        "e1": 'label "New Title"',
        "e2": 'button "Two Updated"',
        "e10": 'button "Ten Updated"',
        "e98": 'entry "User ID" [actions=[activate]]',
        "e5": 'button "Same"',
    }
    out = ax_diff.diff(prev, cur, max_lines=50)
    assert out.splitlines() == [
        '~ e1: label "Old Title" -> "New Title"',
        '~ e2: button "Two" -> "Two Updated"',
        '~ e10: button "Ten" -> "Ten Updated"',
        '+ e98 entry "User ID" [actions=[activate]]',
        '- e42 button "Loading..."',
    ]

    capped = ax_diff.diff(
        {f"e{i}": f'button "b{i}"' for i in range(10)},
        {f"e{i}": f'button "c{i}"' for i in range(10)},
        max_lines=3,
    )
    assert "7 more changes truncated" in capped
    assert ax_diff.diff({}, {}) == ""
    same = {"e1": 'button "Save"'}
    assert ax_diff.diff(same, same) == ""


def test_signature_and_map_from_elements():
    el = UIElement(
        index=3,
        role="AXButton",
        label="Save",
        bounds=(1, 2, 3, 4),
        attributes={"disabled": True, "checked": True, "actions": ["press"]},
    )
    assert ax_diff.ref_of(el) == "e3"
    sig = ax_diff.signature(el)
    assert 'AXButton "Save"' in sig
    assert "[checked]" in sig and "[disabled]" in sig and "[actions=['press']]" in sig
    assert ax_diff.map_from_elements([el]) == {"e3": sig}


def test_bounded_lru_ax_map_evicts_oldest():
    ax_diff.clear_session_ax_state()
    cap = ax_diff._LAST_AX_MAP_MAX
    for i in range(cap + 5):
        ax_diff.store_ax_map((f"s{i}", 1, i), {"e1": f'button "b{i}"'})
    assert len(ax_diff._LAST_AX_MAP) == cap
    assert ax_diff.get_ax_map(("s0", 1, 0)) == {}
    assert ax_diff.get_ax_map((f"s{cap + 4}", 1, cap + 4)) == {"e1": f'button "b{cap + 4}"'}
    ax_diff.clear_session_ax_state()


class _DiffFakeBackend:
    def __init__(self):
        self._last_target = {"pid": 1, "window_id": 2}
        self._last_app = "Demo"
        self.captures: list[str] = []
        self.clicks: list[dict] = []

    def capture(self, mode="som", app=None, pid=None, window_id=None):
        self.captures.append(mode)
        if mode == "ax":
            return CaptureResult(
                mode="ax",
                width=100,
                height=100,
                elements=[
                    UIElement(index=1, role="AXButton", label="Done", bounds=(0, 0, 10, 10), pid=1, window_id=2),
                    UIElement(index=2, role="AXButton", label="Added", bounds=(0, 20, 10, 10), pid=1, window_id=2),
                ],
            )
        return CaptureResult(
            mode="som",
            width=100,
            height=100,
            elements=[
                UIElement(index=1, role="AXButton", label="Save", bounds=(0, 0, 10, 10), pid=1, window_id=2),
            ],
        )

    def click(self, **kw):
        self.clicks.append(kw)
        return ActionResult(ok=True, action="click", effect="confirmed")

    def wait(self, seconds):
        return ActionResult(ok=True, action="wait", effect="confirmed")

    def list_apps(self):
        return [{"name": "Demo"}]

    def focus_app(self, app, raise_window=False):
        return ActionResult(ok=True, action="focus_app", effect="confirmed")


def test_mutating_action_attaches_diff_and_captures_ax_only():
    ax_diff.clear_session_ax_state()
    backend = _DiffFakeBackend()
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="s1")
    assert backend.captures == ["som"]

    out = json.loads(cu_tool._dispatch(backend, "click", {"element": 1}, session_id="s1"))
    assert '~ e1: AXButton "Save" -> "Done"' in out["diff"]
    assert '+ e2 AXButton "Added"' in out["diff"]
    assert backend.captures == ["som", "ax"]
    assert len(backend.clicks) == 1
    ax_diff.clear_session_ax_state()


def test_readonly_actions_skip_extra_ax_capture():
    ax_diff.clear_session_ax_state()
    backend = _DiffFakeBackend()
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="s-ro")
    assert backend.captures == ["som"]

    for action, args in (
        ("wait", {"seconds": 0}),
        ("list_apps", {}),
        ("focus_app", {"app": "Demo"}),
    ):
        out = json.loads(cu_tool._dispatch(backend, action, args, session_id="s-ro"))
        assert "diff" not in out
    assert backend.captures == ["som"]
    ax_diff.clear_session_ax_state()


def test_config_yaml_controls_semantic_diff_and_max_lines(tmp_path: Path, monkeypatch):
    ax_diff.clear_session_ax_state()
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    # semantic_diff: false suppresses extra AX capture through real load_config().
    cfg_path.write_text("computer_use:\n  semantic_diff: false\n", encoding="utf-8")
    backend = _DiffFakeBackend()
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="s-cfg")
    out_off = json.loads(cu_tool._dispatch(backend, "click", {"element": 1}, session_id="s-cfg"))
    assert "diff" not in out_off
    assert backend.captures == ["som"]

    # ax_diff_max_lines: 1 truncates the two-line diff to 1 line + truncation footer.
    cfg_path.write_text("computer_use:\n  semantic_diff: true\n  ax_diff_max_lines: 1\n", encoding="utf-8")
    out_cap = json.loads(cu_tool._dispatch(backend, "click", {"element": 1}, session_id="s-cfg"))
    assert "1 more changes truncated" in out_cap["diff"]
    ax_diff.clear_session_ax_state()
