"""Compact browser perception preamble + Playwright-style CDP locators (P-078)."""
from __future__ import annotations

from tools.browser_use_compact import COMPACT_HELPERS_PREAMBLE


def _namespace(cdp):
    ns = {"cdp": cdp, "click_at_xy": None}
    exec(compile(COMPACT_HELPERS_PREAMBLE, "<preamble>", "exec"), ns)
    return ns


def _ax(role, name, backend, *, ignored=False, actions=None):
    node = {"role": {"value": role}, "name": {"value": name},
            "ignored": ignored, "backendDOMNodeId": backend}
    if actions:
        node["actions"] = actions
    return node


def test_preamble_compiles():
    compile(COMPACT_HELPERS_PREAMBLE, "<preamble>", "exec")


def test_inspect_compact_prints_refs_attributes_and_truncation(monkeypatch):
    nodes = [
        _ax("checkbox", "Select user37", 1),
        _ax("link", "user37", 2),
        _ax("combobox", "Status user37", 3),
        _ax("button", "Delete user37", 4),
        _ax("StaticText", "not actionable", 5),
        _ax("button", "Ignored", 6, ignored=True),
        _ax("button", "Fifth", 7),
    ]
    attrs = {
        1: ["checked", "true"],
        2: ["href", "/users/37"],
        3: ["expanded", "false"],
    }

    def cdp(method, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": nodes}
        if method == "DOM.getAttributes":
            raw = attrs.get(kw.get("backendNodeId"), [])
            return {"attributes": raw}
        raise AssertionError(method)

    ns = _namespace(cdp)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    text = ns["inspect_compact"](max_elements=4)
    lines = text.splitlines()
    assert lines[0] == 'e1 checkbox "Select user37" [checked]'
    assert lines[1] == 'e2 link "user37" [href=/users/37]'
    assert lines[2] == 'e3 combobox "Status user37" [expanded=false]'
    assert lines[3] == 'e4 button "Delete user37"'
    assert "1 more elements truncated" in lines[4]
    assert printed and printed[0] == text
    assert ns["query_element"]("e2")["backendNodeId"] == 2
    assert ns["inspect_compact"](max_elements=2, print_result=False) is None


def test_inspect_compact_scope_selector_and_miss_note(monkeypatch):
    def cdp(method, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "In", 101), _ax("button", "Out", 202)]}
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelector":
            return {"nodeId": 2} if kw.get("selector") == "#scope" else {"nodeId": 0}
        if method == "DOM.describeNode":
            return {"node": {"backendNodeId": 101}}
        if method == "DOM.querySelectorAll":
            return {"nodeIds": []}
        if method == "DOM.getAttributes":
            return {"attributes": []}
        raise AssertionError(method)

    ns = _namespace(cdp)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    out = ns["inspect_compact"](scope_selector="#scope", print_result=True)
    assert "In" in out and "Out" not in out
    miss = ns["inspect_compact"](scope_selector="#missing", print_result=True)
    assert "did not match" in miss


def test_locator_auto_wait_click_and_timeout():
    polls = {"boxes": 0}

    def cdp(method, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "Submit", 10)]}
        if method == "DOM.getBoxModel":
            polls["boxes"] += 1
            if polls["boxes"] < 3:
                raise RuntimeError("not visible yet")
            return {"model": {"content": [10, 20, 30, 20, 30, 40, 10, 40]}}
        if method == "DOM.scrollIntoViewIfNeeded":
            return {}
        if method == "Input.dispatchMouseEvent":
            return {}
        raise AssertionError(method)

    ns = _namespace(cdp)
    clicks = []
    ns["click_at_xy"] = lambda x, y: clicks.append((x, y))
    loc = ns["by_role"]("button", name="Submit")
    assert loc.count() == 1
    assert loc.click(timeout=5) is True
    assert clicks == [(20.0, 30.0)]
    assert ns["by_label"]("missing").count() == 0
    # timeout raises RuntimeError after the deadline (no visible box ever)
    def never_visible(method, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "Gone", 11)]}
        if method == "DOM.getBoxModel":
            raise RuntimeError("no box")
        return {}

    ns2 = _namespace(never_visible)
    import pytest
    with pytest.raises(RuntimeError, match="timed out"):
        ns2["by_text"]("Gone").wait_for(state="visible", timeout=0.05)


def test_locator_fill_and_input_value():
    calls = []

    def cdp(method, **kw):
        calls.append((method, kw))
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("textbox", "Email", 20)]}
        if method == "DOM.getAttributes":
            return {"attributes": ["value", "old@example.com"]}
        if method == "DOM.getBoxModel":
            return {"model": {"content": [0, 0, 10, 0, 10, 10, 0, 10]}}
        if method in ("DOM.focus", "DOM.scrollIntoViewIfNeeded", "Input.dispatchKeyEvent", "Input.insertText"):
            return {}
        raise AssertionError(method)

    ns = _namespace(cdp)
    loc = ns["by_label"]("Email")
    assert loc.input_value() == "old@example.com"
    assert loc.fill("new@example.com") is True
    assert any(m == "Input.insertText" and kw.get("text") == "new@example.com" for m, kw in calls)
    assert ns["by_text"]("missing").count() == 0
    import pytest
    with pytest.raises(RuntimeError):
        ns["query_element"]("e99")
