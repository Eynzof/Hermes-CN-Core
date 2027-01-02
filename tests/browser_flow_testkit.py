"""Test helpers for browser_exec visual workflow tests (no model API required).

Two layers:
- ``FakeHarnessDriver``: a real child Python process command running the model's
  real preamble/bootstrap via ``exec`` with stubbed CDP/JS helpers backed by a
  JSON state file on disk (records CSS mouse events, navigations, files set, etc.).
- ``install_fake_route``: monkeypatches route/session plumbing that otherwise
  launches browsers or attaches supervisor sockets, leaving subprocess execution
  real (``_run_cli_killing_process_group`` unpatched) unless overridden.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


# Executed with ``python -c DRIVER state_json_path`` as the harness command.
# Reads workflow stdin (preamble + bootstrap) and execs it in globals(), matching
# browser_harness.run's execution model. CDP/js responses come from a small stateful
# fake page persisted to ``state_json_path``.
FAKE_HARNESS_DRIVER = r"""
import base64, io, json, os, sys
from PIL import Image, ImageDraw

STATE_PATH = sys.argv[1]

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_PATH)

def geometry(st):
    return {
        "width": st.get("vw", 1280), "height": st.get("vh", 720),
        "dpr": st.get("dpr", 1), "url": st.get("url", "about:blank"),
    }

def render_png(st):
    w = int(st.get("vw", 1280) * st.get("dpr", 1))
    h = int(st.get("vh", 720) * st.get("dpr", 1))
    bg = st.get("bg", [40, 80, 140])
    img = Image.new("RGB", (w, h), tuple(bg))
    if st.get("draw_marker"):
        d = ImageDraw.Draw(img)
        box = st.get("marker_box", [10, 10, 110, 70])
        d.rectangle(box, fill=tuple(st.get("marker_color", [240, 240, 240])))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")

def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
    st = load_state()
    st.setdefault("cdp_calls", []).append({"method": method, "params": {k: v for k, v in params.items()}})
    if st.get("fail_cdp_after_record") and st["fail_cdp_after_record"] == method and method != "Page.captureScreenshot":
        save_state(st)
        raise RuntimeError("injected post-dispatch CDP failure")
    if method == "Emulation.setDeviceMetricsOverride":
        if st.get("emulation_fails"):
            save_state(st)
            raise RuntimeError("emulation not supported")
        st["emulation_applied"] = True
        save_state(st)
        return {}
    if method == "Page.captureScreenshot":
        if st.get("screenshot_fails"):
            save_state(st)
            raise RuntimeError("screenshot failed")
        save_state(st)
        return {"data": render_png(st), "format": params.get("format", "png")}
    if method == "Page.navigate":
        st["url"] = params.get("url", st.get("url"))
        st["nav_count"] = st.get("nav_count", 0) + 1
        save_state(st)
        return {}
    if method in ("Input.dispatchMouseEvent", "Input.insertText", "Input.dispatchKeyEvent"):
        ev = {"method": method, **params}
        st.setdefault("events", []).append(ev)
        if method == "Input.dispatchMouseEvent" and params.get("type") == "mousePressed":
            x, y = params.get("x"), params.get("y")
            st.setdefault("clicks_css", []).append([x, y])
            if st.get("save_on_click") and abs(x - st.get("save_xy", [0, 0])[0]) < 40 and abs(y - st.get("save_xy", [0, 0])[1]) < 40:
                st["url"] = st.get("save_url", st.get("url"))
            if st.get("cross_site_on_click"):
                st["url"] = st.get("cross_site_url", "https://other.example/after")
            if st.get("block_label_on_click"):
                st["press_seen"] = st.get("press_seen", 0) + 1
                if st["press_seen"] >= st.get("block_from_click_index", 1):
                    st["blocked_label"] = st.get("block_label_on_click")
            if st.get("bg_step"):
                st["bg"] = [min(255, (st.get("bg", [40, 80, 140])[0] + st["bg_step"]) % 256), 80, 140]
        save_state(st)
        return {}
    if method == "DOM.getNodeForLocation":
        save_state(st)
        return {"backendNodeId": 4242, "nodeId": 77}
    if method == "Runtime.evaluate":
        save_state(st)
        if st.get("no_file_input"):
            return {"result": {"type": "object", "subtype": "null", "value": None}}
        return {"result": {"type": "object", "subtype": "node", "objectId": "fake-file-input-obj"}}
    if method == "Runtime.callFunctionOn":
        save_state(st)
        return {"result": {"type": "boolean", "value": bool(st.get("input_multiple", False))}}
    if method in ("DOM.enable", "DOM.setFileInputFiles", "DOM.describeNode", "Page.addScriptToEvaluateOnNewDocument"):
        if method == "DOM.setFileInputFiles":
            st.setdefault("uploads_set", []).append(list(params.get("files", [])))
        if method == "DOM.describeNode":
            save_state(st)
            return {"node": {"attributes": st.get("input_attrs", ["type", "file"])}}
        save_state(st)
        return {} if method != "Page.addScriptToEvaluateOnNewDocument" else {"identifier": "1"}
    save_state(st)
    return {}

def fake_js(expr, target_id=None):
    st = load_state()
    st.setdefault("js_calls", []).append(str(expr)[:300])
    s = str(expr)
    if "visualViewport" in s and "location.href" in s:
        g = geometry(st)
        save_state(st)
        return g
    if "visualViewport" in s:
        save_state(st)
        return {"width": st.get("vw", 1280), "height": st.get("vh", 720)}
    if "__hermesBlockedAction" in s and "=>" in s or ("__hermesBlockedAction" in s and "const" in s):
        val = st.get("blocked_label", "")
        st["blocked_label"] = ""
        save_state(st)
        return val
    if s.strip() == "location.href":
        save_state(st)
        return st.get("url", "about:blank")
    if "location.href" in s:
        save_state(st)
        return st.get("url", "about:blank")
    save_state(st)
    return None

def fake_press_key(key, modifiers=0):
    st = load_state()
    st.setdefault("press_keys", []).append([key, modifiers])
    save_state(st)
    return None

def fake_goto_url(url):
    fake_cdp("Page.navigate", url=url)
    return {"ok": True}

def fake_wait_for_load(timeout=15.0):
    return True

def fake_current_tab():
    return {"targetId": "fake-target-1"}

def fake_page_info():
    st = load_state()
    return {"url": st.get("url", "about:blank"), "title": "Fake"}

type_text = lambda text: fake_cdp("Input.insertText", text=text)
click_at_xy = lambda x, y, button="left", clicks=1: (fake_cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button=button, clickCount=clicks), fake_cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button=button, clickCount=clicks))
fill_input = lambda selector, text, **kw: fake_cdp("Input.insertText", text=text)
upload_file = lambda selector, path: fake_cdp("DOM.setFileInputFiles", files=[path] if isinstance(path, str) else list(path), nodeId=1)
switch_tab = lambda target, activate=False: None
ensure_real_tab = lambda: None
new_tab = lambda url="about:blank": fake_goto_url(url) and "fake-target-1"

g = globals()
g.update(cdp=fake_cdp, js=fake_js, press_key=fake_press_key, type_text=type_text,
         goto_url=fake_goto_url, wait_for_load=fake_wait_for_load, current_tab=fake_current_tab,
         page_info=fake_page_info, click_at_xy=click_at_xy, fill_input=fill_input, upload_file=upload_file,
         switch_tab=switch_tab, ensure_real_tab=ensure_real_tab, new_tab=new_tab)
code = sys.stdin.read()
exec(code, g)
"""


def write_fake_state(tmp_path: Path, name: str = "fake_page.json", **initial) -> Path:
    state = {
        "url": "http://127.0.0.1:8765/start", "vw": 1280, "vh": 720, "dpr": 1,
        "bg": [40, 80, 140], "events": [], "clicks_css": [], "cdp_calls": [], "js_calls": [],
    }
    state.update(initial)
    p = tmp_path / name
    p.write_text(json.dumps(state), encoding="utf-8")
    return p


def read_fake_state(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def install_visual_mode(monkeypatch, workflow_overrides: dict | None = None, *, native: bool = True) -> None:
    import tools.browser_use_cli as bu

    wf = {"mode": "visual"}
    if workflow_overrides:
        wf.update(workflow_overrides)
    base_cfg = {"workflow": wf}

    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: base_cfg)
    monkeypatch.setattr(bu, "_find_cli", lambda: ["python", "-m", "browser_harness.run"])
    monkeypatch.setattr(bu, "_attach_vault_supervisor", lambda env, task_id: None)
    monkeypatch.setattr(bu, "_record_driven_tab", lambda env, task_id: None)
    monkeypatch.setattr(bu, "_own_harness_daemon", lambda env: False)
    monkeypatch.setattr(bu, "_reload_if_republished", lambda env, generation: None)
    monkeypatch.setattr(bu, "_route_exec_current",
                        lambda env, session, task_id, local, sidecar, key: (dict(env), None, sidecar, 1))
    monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: native)


def install_fake_subprocess(monkeypatch, state_path: Path) -> None:
    """Run real child Python subprocesses executing the real preamble/bootstrap against the fake CDP driver."""
    import sys
    import tools.browser_use_shot as shot

    driver = state_path.with_suffix(".driver.py")
    driver.write_text(FAKE_HARNESS_DRIVER, encoding="utf-8")
    monkeypatch.setattr(shot, "harness_command",
                        lambda cmd, activate="never", upload_guard=False: [sys.executable, str(driver), str(state_path)])


def install_fake_page_runner(monkeypatch, report_factory=None, *, frame_bytes_fn=None, timeout: bool = False):
    """Simulate the subprocess boundary for pure host orchestration tests.

    ``report_factory(code, cfg, report)`` can mutate or return a report dict; a
    simple frame PNG is written to the expected orig path unless ``capture`` is False.
    Asserts flow.json was already persisted with the incremented batches_used.
    """
    import io
    from pathlib import Path
    from types import SimpleNamespace
    from PIL import Image
    import tools.browser_use_cli as bu
    from tools.browser_use_flow_io import atomic_write_json

    calls = []

    def fake_run(cmd, stdin_code, env, timeout_s):
        home = Path(env.get("HERMES_HOME") or os.environ.get("HERMES_HOME", ""))
        flows_root = home / "cache" / "browser-use" / "flows"
        cfgs = sorted(flows_root.glob("*/batches/batch-*.request.json"), key=lambda p: p.stat().st_mtime_ns)
        req = json.loads(cfgs[-1].read_text(encoding="utf-8"))
        cfg = req["page_cfg"]
        flow = json.loads((Path(cfg["flow_dir"]) / "flow.json").read_text(encoding="utf-8"))
        used = flow["counters"]["batches_used"]
        assert used == cfg["frame_seq"], f"batches_used must be persisted before Popen (used={used}, seq={cfg['frame_seq']})"
        calls.append({"stdin": stdin_code, "cfg": cfg, "env": dict(env), "timeout": timeout_s, "flow_used": used})
        if timeout:
            raise bu.subprocess.TimeoutExpired(cmd, timeout_s, output="partial", stderr="")

        report = {
            "report_complete": True, "commands": 1, "actions": {"click": 1}, "typed": [],
            "temporary_only": True, "waits": 0, "requests_made": 1,
            "dispatch_records": [{"op": "click", "ok": True}],
            "readback_accepted": [], "early_readbacks": 0, "todo_request": None,
            "log": [], "refusals": [], "checkpoint": False, "deadline": False,
            "needs_view": True, "coordinate_mode": cfg["coordinate_mode"],
            "last_url": "http://127.0.0.1:8765/next",
            "frame": {"css_width": 1280, "css_height": 720, "dpr": 1, "url": "http://127.0.0.1:8765/next"},
        }
        frame_seq = cfg["frame_seq"]
        ext = ".png"
        orig_path = Path(cfg["flow_dir"]) / "frames" / f"frame-{frame_seq:04d}.orig{ext}"
        img = Image.new("RGB", (1280, 720), (40, 80, 140))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw = frame_bytes_fn(used) if frame_bytes_fn else buf.getvalue()
        orig_path.parent.mkdir(parents=True, exist_ok=True)
        orig_path.write_bytes(raw)
        report["frame"]["path"] = str(orig_path)
        report["frame_captured"] = True
        if report_factory is not None:
            model_code = Path(cfg["code_path"]).read_text(encoding="utf-8")
            custom = report_factory(model_code, cfg, report)
            if isinstance(custom, dict):
                report = custom
        atomic_write_json(cfg["batch_json_path"], report)
        return SimpleNamespace(returncode=0, stdout="batch done\n", stderr="")

    monkeypatch.setattr(bu, "_run_cli_killing_process_group", fake_run)
    import tools.browser_use_shot as shot
    monkeypatch.setattr(shot, "harness_command", lambda cmd, activate="never", upload_guard=False: cmd)
    return calls


class VisualEnv:
    """Bundle of common visual-mode patches + dispatch helpers for one test."""

    def __init__(self, monkeypatch, tmp_path, overrides=None, native=True, real_child=True):
        import tools.browser_use_cli as bu
        from hermes_constants import get_hermes_home
        from tools.browser_use_flow_io import flow_dir_for, load_flow

        self.bu = bu
        self.tmp_path = tmp_path
        self.box = {"wf": {"mode": "visual", **(overrides or {})}, "base": {}}
        monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {**self.box["base"], "workflow": dict(self.box["wf"])})
        monkeypatch.setattr(bu, "_find_cli", lambda: ["python", "-m", "browser_harness.run"])
        monkeypatch.setattr(bu, "_attach_vault_supervisor", lambda env, task_id: None)
        monkeypatch.setattr(bu, "_record_driven_tab", lambda env, task_id: None)
        monkeypatch.setattr(bu, "_own_harness_daemon", lambda env: False)
        monkeypatch.setattr(bu, "_reload_if_republished", lambda env, generation: None)
        self.route_calls = []
        monkeypatch.setattr(bu, "_route_exec_current", self._fake_route)
        monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: native)
        self.state_path = write_fake_state(tmp_path)
        self.fake_cmd_patch = None
        if real_child:
            install_fake_subprocess(monkeypatch, self.state_path)

    def _fake_route(self, env, session, task_id, local, sidecar, key):
        self.route_calls.append({"local_sidecar_in": sidecar, "local": local})
        return dict(env), None, sidecar, 1

    def flow_dir(self, task_id="task-1", session_id="sess-1", session=""):
        from hermes_constants import get_hermes_home
        from tools.browser_use_flow_io import flow_dir_for
        return flow_dir_for(session_id=session_id, task_id=task_id, session=session, home=get_hermes_home())

    def flow(self, task_id="task-1", session_id="sess-1", session=""):
        from tools.browser_use_flow_io import load_flow
        return load_flow(self.flow_dir(task_id, session_id, session))

    def save_flow(self, flow, task_id="task-1", session_id="sess-1", session=""):
        from tools.browser_use_flow_io import save_flow
        save_flow(self.flow_dir(task_id, session_id, session), flow)

    def dispatch(self, args, task_id="task-1", session_id="sess-1", **kw):
        from tools.registry import registry
        return registry.dispatch("browser_exec", args, task_id=task_id, session_id=session_id, **kw)


def payload_of(res):
    if isinstance(res, dict) and res.get("_multimodal"):
        return json.loads(res["text_summary"])
    if isinstance(res, str):
        return json.loads(res)
    return res
