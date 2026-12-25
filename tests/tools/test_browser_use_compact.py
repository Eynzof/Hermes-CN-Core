"""Behavior contracts for browser_exec compact perception and live locators (P-176)."""
from __future__ import annotations

import json
import os
import sys
import textwrap
from types import SimpleNamespace

import pytest

import tools.browser_use_cli as bu_cli
import tools.browser_use_compact as bu_compact
import tools.browser_use_shot as bu_shot
from browser import session as bs
from browser import session_cloud as bs_cloud


def _ax(role: str, name: str, backend: int, *, ignored: bool = False, actions: list[str] | None = None) -> dict:
    node: dict = {
        "role": {"value": role},
        "name": {"value": name},
        "ignored": ignored,
        "backendDOMNodeId": backend,
    }
    if actions:
        node["actions"] = actions
    return node


def test_inspect_compact_formats_refs_attributes_truncation_and_query(monkeypatch):
    nodes = [
        _ax("checkbox", "Select alice", 1),
        _ax("link", "alice", 2),
        _ax("combobox", "Role alice", 3),
        _ax("button", "Delete alice", 4),
        _ax("StaticText", "not actionable", 5),
        _ax("button", "Ignored button", 6, ignored=True),
        _ax("button", "Fifth actionable", 7),
    ]
    attrs = {
        1: ["checked", "true"],
        2: ["href", "/users/alice"],
        3: ["expanded", "false"],
        4: ["disabled", "true"],
    }

    def cdp(method: str, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": nodes}
        if method == "DOM.getAttributes":
            return {"attributes": attrs.get(kw.get("backendNodeId"), [])}
        raise AssertionError(method)

    helpers = bu_compact.make_compact_helpers(cdp)
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))

    text = helpers["inspect_compact"](max_elements=4)
    lines = text.splitlines()
    assert lines[0] == 'e1 checkbox "Select alice" [checked]'
    assert lines[1] == 'e2 link "alice" [href=/users/alice]'
    assert lines[2] == 'e3 combobox "Role alice" [expanded=false]'
    assert lines[3] == 'e4 button "Delete alice" [disabled]'
    assert "1 more elements truncated" in lines[4]
    assert printed and printed[0] == text

    rec = helpers["query_element"]("e2")
    assert rec["backendNodeId"] == 2
    assert rec["role"] == "link"
    assert rec["attributes"]["href"] == "/users/alice"

    with pytest.raises(RuntimeError, match="unknown compact ref"):
        helpers["query_element"]("e99")

    assert helpers["inspect_compact"](max_elements=2, print_result=False) is None


def test_inspect_compact_scope_selector_filters_and_reports_miss(monkeypatch):
    def cdp(method: str, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "Inside", 101), _ax("button", "Outside", 202)]}
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelector":
            return {"nodeId": 2} if kw.get("selector") == "#panel" else {"nodeId": 0}
        if method == "DOM.describeNode":
            return {"node": {"backendNodeId": 101}}
        if method == "DOM.querySelectorAll":
            return {"nodeIds": []}
        if method == "DOM.getAttributes":
            return {"attributes": []}
        raise AssertionError(method)

    helpers = bu_compact.make_compact_helpers(cdp)
    monkeypatch.setattr("builtins.print", lambda *a, **k: None)

    scoped = helpers["inspect_compact"](scope_selector="#panel")
    assert "Inside" in scoped and "Outside" not in scoped

    miss = helpers["inspect_compact"](scope_selector="#missing")
    assert "did not match" in miss


def test_live_locators_auto_wait_click_and_timeout():
    polls = {"boxes": 0}
    now = {"t": 0.0}

    def fake_clock() -> float:
        return now["t"]

    def fake_sleep(dt: float) -> None:
        now["t"] += dt

    def cdp(method: str, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "Submit Order", 10), _ax("button", "Cancel", 11)]}
        if method == "DOM.getBoxModel":
            polls["boxes"] += 1
            if polls["boxes"] < 3:
                raise RuntimeError("not laid out yet")
            return {"model": {"content": [10, 20, 30, 20, 30, 40, 10, 40]}}
        if method == "DOM.scrollIntoViewIfNeeded":
            return {}
        raise AssertionError(method)

    clicks: list[tuple[float, float]] = []
    helpers = bu_compact.make_compact_helpers(
        cdp,
        click_at_xy_fn=lambda x, y: clicks.append((x, y)),
        poll_interval=0.05,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
    )

    loc = helpers["by_role"]("button", name="Submit")
    assert loc.count() == 1
    assert helpers["by_role"]("button", name="Submit", exact=True).count() == 0
    assert loc.click(timeout=5) is True
    assert clicks == [(20.0, 30.0)]
    assert helpers["by_label"]("missing").count() == 0

    def never_visible(method: str, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "Ghost", 12)]}
        if method == "DOM.getBoxModel":
            raise RuntimeError("hidden")
        return {}

    now["t"] = 0.0
    helpers2 = bu_compact.make_compact_helpers(
        never_visible, poll_interval=0.05, sleep_fn=fake_sleep, clock_fn=fake_clock
    )
    with pytest.raises(RuntimeError, match="timed out"):
        helpers2["by_text"]("Ghost").wait_for(state="visible", timeout=0.1)


def test_live_locator_fill_and_input_value_with_runtime_fallback():
    calls: list[tuple[str, dict]] = []

    def cdp(method: str, **kw):
        calls.append((method, kw))
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("textbox", "Email", 20), _ax("textbox", "Phone", 21)]}
        if method == "DOM.getAttributes":
            if kw.get("backendNodeId") == 20:
                return {"attributes": ["value", "old@example.com"]}
            return {"attributes": []}
        if method == "DOM.resolveNode":
            return {"object": {"objectId": "obj-21"}}
        if method == "Runtime.callFunctionOn":
            return {"result": {"value": "13800000000"}}
        if method == "DOM.getBoxModel":
            return {"model": {"content": [0, 0, 20, 0, 20, 10, 0, 10]}}
        if method in ("DOM.focus", "DOM.scrollIntoViewIfNeeded", "Input.dispatchKeyEvent", "Input.insertText"):
            return {}
        raise AssertionError(method)

    helpers = bu_compact.make_compact_helpers(cdp)
    email = helpers["by_label"]("Email")
    assert email.input_value() == "old@example.com"
    assert email.fill("new@example.com") is True
    assert any(m == "Input.insertText" and kw.get("text") == "new@example.com" for m, kw in calls)

    phone = helpers["by_label"]("Phone")
    assert phone.input_value() == "13800000000"


def test_shot_install_exposes_compact_helpers_without_overwriting_workspace_override():
    def fake_cdp(method: str, **kw):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [_ax("button", "Go", 1)]}
        if method == "DOM.getAttributes":
            return {"attributes": []}
        return {}

    custom_by_text = lambda text: f"custom:{text}"
    mod = SimpleNamespace(
        cdp=fake_cdp,
        current_tab=lambda: {"targetId": "T1"},
        capture_screenshot=lambda *a, **k: "",
        new_tab=lambda *a, **k: "T2",
        click_at_xy=lambda x, y: None,
        by_text=custom_by_text,
    )
    bu_shot.install(mod, activate=bu_shot.ACTIVATE_NEVER)
    for name in ("inspect_compact", "query_element", "by_role", "by_label", "by_text"):
        assert callable(getattr(mod, name))
    assert mod.by_text is custom_by_text
    assert 'e1 button "Go"' in mod.inspect_compact(print_result=True)


def test_helpers_digest_documents_compact_and_live_locators():
    overrides = bu_cli._dynamic_schema_overrides()
    desc = overrides["description"]
    assert "inspect_compact()" in desc
    assert "by_role/by_label/by_text" in desc


def test_browser_exec_e2e_harness_preimports_compact_helpers(monkeypatch, tmp_path):
    """Real browser_harness.run receives compact helpers via browser_use_shot.install without modifying stdin."""
    fake_transport = textwrap.dedent("""\
        import browser_harness.helpers as h
        import browser_harness.admin as admin
        import browser_harness.telemetry as telemetry

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Accessibility.getFullAXTree":
                return {"nodes": [
                    {"role": {"value": "button"}, "name": {"value": "Launch"}, "ignored": False, "backendDOMNodeId": 42}
                ]}
            if method == "DOM.getAttributes":
                return {"attributes": ["disabled", "false"]}
            if method == "DOM.getBoxModel":
                return {"model": {"content": [4, 6, 24, 6, 24, 16, 4, 16]}}
            if method in ("DOM.scrollIntoViewIfNeeded", "Input.dispatchMouseEvent"):
                return {}
            raise AssertionError(method)

        h.cdp = cdp
        h._send = lambda req: {}
        h.current_tab = lambda: {"targetId": "T1", "target_id": "T1", "url": "about:blank", "title": ""}
        admin.ensure_daemon = admin.print_update_banner = lambda *a, **k: None
        admin.daemon_alive = lambda *a, **k: True
        admin.daemon_browser_kind = lambda *a, **k: None
        telemetry.is_enabled = lambda: False
        telemetry.capture_cli_event = lambda *a, **k: None
    """)
    fake_dir = tmp_path / "fake_transport"
    fake_dir.mkdir()
    (fake_dir / "sitecustomize.py").write_text(fake_transport, encoding="utf-8")

    monkeypatch.delenv("BU_NAME", raising=False)
    monkeypatch.delenv("BU_AUTOSPAWN", raising=False)
    monkeypatch.setattr("browser.session_cdp.get_cdp_override", lambda: "")
    monkeypatch.setattr("browser.session_cdp.get_cdp_override_raw", lambda: "")
    monkeypatch.setattr(bu_cli, "_attach_vault_supervisor", lambda env, task_id: None)
    monkeypatch.setattr(bu_cli, "_exec_route_is_sidecar", {}, raising=False)
    monkeypatch.setattr(bu_cli, "_driven_daemons", {})
    monkeypatch.setattr(bs_cloud, "get_cloud_provider", lambda: None)
    monkeypatch.setattr(
        bs,
        "get_session_info",
        lambda key: {"cdp_url": f"ws://127.0.0.1:47000/devtools/browser/{key}", "features": {"local": True}},
    )
    site_dir = bu_cli._harness_site_dir()
    monkeypatch.setattr(bu_cli, "_harness_site_dir", lambda: os.pathsep.join([str(fake_dir), site_dir]))
    monkeypatch.setattr(bu_cli, "_find_cli", lambda: [sys.executable, "-m", "browser_harness.run"])

    code = (
        "text = inspect_compact(print_result=True)\n"
        "rec = query_element('e1')\n"
        "cnt = by_role('button', name='Launch').count()\n"
        "print('OK', rec['backendNodeId'], cnt)\n"
    )
    result = json.loads(bu_cli.browser_exec(code, task_id="t-compact", timeout_s=60))
    assert result["success"] is True, result.get("stderr") or result
    assert 'e1 button "Launch"' in result["output"]
    assert "OK 42 1" in result["output"]
