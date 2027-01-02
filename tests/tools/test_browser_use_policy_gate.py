"""End-to-end page.navigate and page.dialog through real child + real loopback gate."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests.browser_flow_testkit import VisualEnv, payload_of, read_fake_state


@pytest.fixture
def vf(monkeypatch, tmp_path):
    return VisualEnv(monkeypatch, tmp_path, {"image_edge": 1024}, native=True, real_child=True)


def test_dynamic_private_url_navigate_refused_at_gate_zero_navigation(vf, monkeypatch):
    monkeypatch.setattr("tools.browser_url_policy.hybrid_routes_locally", lambda url: "10.255.255.1" in url)
    safety_urls = []
    real_safety = __import__("tools.browser_url_policy", fromlist=["evaluate_url_safety"]).evaluate_url_safety

    def spy_safety(url, *, auto_local=False):
        safety_urls.append(url)
        return real_safety(url, auto_local=auto_local)

    monkeypatch.setattr("tools.browser_url_policy.evaluate_url_safety", spy_safety)
    before = read_fake_state(vf.state_path)
    # Build URL dynamically: no complete private URL literal in source for _code_url_verdict to pre-route on.
    code = "u = 'http' + '://10.255.255.1:9/private'\npage.navigate(u)\npage.click(10, 10)\n"
    out = payload_of(vf.dispatch({"code": code}))
    rec = out["receipt"]
    assert rec["status"] == "rejected"
    assert rec.get("error_code") == "route_mismatch_private_url"
    assert rec.get("effect") == "none" and rec["commands"] == 0
    after = read_fake_state(vf.state_path)
    assert after.get("nav_count", 0) == before.get("nav_count", 0), "Page.navigate must not be dispatched on gate refusal"
    assert after["url"] == before["url"]
    # route_mismatch refusal happens before evaluate_url_safety for the private URL
    assert all("10.255.255.1" not in u for u in safety_urls)


def test_valid_local_navigate_goes_through_gate_and_checkpoints(vf):
    out = payload_of(vf.dispatch({"code": "page.navigate('http://127.0.0.1:8765/next')\npage.click(10, 10)\n"}))
    rec = out["receipt"]
    assert rec["status"] == "checkpoint", out
    assert rec["commands"] == 1
    st = read_fake_state(vf.state_path)
    assert st["url"].endswith("/next") and st.get("nav_count") == 1
    assert st.get("clicks_css", []) == [], "page.navigate must end batch before subsequent click"


def test_navigate_file_scheme_refused_without_gate_or_navigation(vf):
    out = payload_of(vf.dispatch({"code": "page.navigate('file:///C:/Windows/System32/drivers/etc/hosts')\n"}))
    rec = out["receipt"]
    assert rec["status"] == "rejected" and rec.get("error_code") == "unsupported_scheme"
    st = read_fake_state(vf.state_path)
    assert st.get("nav_count", 0) == 0


def test_page_dialog_status_and_respond_via_host_supervisor(vf, monkeypatch):
    import tools.browser_supervisor as bsup

    d = SimpleNamespace(id="dlg-1", to_dict=lambda: {"id": "dlg-1", "type": "prompt", "message": "Name?"})
    calls = []

    class FakeSup:
        def snapshot(self):
            return SimpleNamespace(pending_dialogs=(d,), active=True)

        def respond_to_dialog(self, action, *, prompt_text=None, dialog_id=None, timeout=10.0):
            calls.append((action, prompt_text, dialog_id))
            return {"ok": True, "dialog": {"id": "dlg-1", "type": "prompt"}}

    monkeypatch.setattr(bsup, "SUPERVISOR_REGISTRY", SimpleNamespace(get=lambda task_id: FakeSup()))
    out = payload_of(vf.dispatch({"code": "page.log(page.dialog(action='status'))\n"}))
    assert "error" not in out or "receipt" in out
    files = sorted((vf.flow_dir() / "batches").glob("batch-[0-9][0-9][0-9][0-9].json"), key=lambda p: p.name)
    rep = json.loads(files[-1].read_text(encoding="utf-8"))
    logged = rep["log"][0]
    assert logged["pending_dialogs"][0]["id"] == "dlg-1"
    assert logged["supervisor_attached"] is True

    out2 = payload_of(vf.dispatch({"code": "page.dialog(action='accept', prompt_text='Bob')\n"}))
    assert out2["receipt"]["status"] == "completed"
    assert calls == [("accept", "Bob", None)]
    st = read_fake_state(vf.state_path)
    assert not any(c["method"] == "Page.handleJavaScriptDialog" for c in st.get("cdp_calls", []))


def test_page_dialog_invalid_accept_refused_without_supervisor_call(vf, monkeypatch):
    import tools.browser_supervisor as bsup
    calls = []
    fake = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(pending_dialogs=(), active=True),
        respond_to_dialog=lambda **kw: calls.append(kw) or {"ok": True},
    )
    monkeypatch.setattr(bsup, "SUPERVISOR_REGISTRY", SimpleNamespace(get=lambda task_id: fake))
    out = payload_of(vf.dispatch({"code": "page.dialog(action='respond')\n"}))
    assert out["receipt"]["status"] == "rejected"
    assert out["receipt"].get("error_code") == "invalid_args"
    assert calls == []
