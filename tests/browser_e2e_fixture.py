"""Shared real-Chromium + local http.server fixture helpers for visual workflow E2E tests."""

from __future__ import annotations

import json
import os
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest


def host_chromium_exe() -> str | None:
    """System Chromium-family binary outside the real Hermes home (hermetic-guard safe)."""
    import shutil

    candidates = []
    if sys.platform == "win32":
        bases = []
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name, "").strip()
            if base:
                bases.append(Path(base))
        pf = os.environ.get("ProgramFiles", r"C:\Program Files").strip()
        bases.append(Path(pf).parent / "Program Files (x86)")
        for b in bases:
            candidates.extend([
                b / "Google" / "Chrome" / "Application" / "chrome.exe",
                b / "Chromium" / "Application" / "chrome.exe",
                b / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ])
    elif sys.platform == "darwin":
        candidates.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
        candidates.append(Path("/Applications/Chromium.app/Contents/MacOS/Chromium"))
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    for p in candidates:
        try:
            if p.is_file():
                return str(p)
        except OSError:
            continue
    return None


DEFAULT_PAGE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Fixture Page 1</title></head>
<body style="margin:0; background:#22446e; font-family:sans-serif;">
  <div id="box" style="position:absolute; left:20px; top:20px; color:#fff; font-size:20px;">Initial label</div>
  <button id="btn" style="position:absolute; left:600px; top:330px; width:80px; height:60px;">Go</button>
  <button id="submit-btn" style="position:absolute; left:800px; top:330px; width:120px; height:50px;">提交</button>
  <input id="prefilled" style="position:absolute; left:100px; top:120px; width:240px; height:28px;" value="ORIGINAL_VALUE" />
  <input id="blankfield" style="position:absolute; left:100px; top:200px; width:240px; height:28px;" value="" />
  <input id="passfield" type="password" style="position:absolute; left:100px; top:280px; width:240px; height:28px;" value="origpass" />
  <input id="f1" type="file" style="position:absolute; left:100px; top:480px; width:300px;" />
  <input id="fm" type="file" multiple style="position:absolute; left:500px; top:480px; width:300px;" />
  <button id="save-btn" style="position:absolute; left:560px; top:560px; width:160px; height:50px;" onclick="location.href='/saved'">Save</button>
  <script>
    window.__submitEvents = 0;
    function note(kind, extra) {
      fetch('/record', {method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(Object.assign({kind: kind}, extra || {}))});
    }
    document.getElementById('btn').addEventListener('click', e => {
      document.getElementById('box').textContent = 'Clicked Go';
      document.getElementById('box').style.color = '#ffee00';
      note('btn_click', {x: e.clientX, y: e.clientY});
    });
    document.getElementById('submit-btn').addEventListener('click', e => {
      window.__submitEvents += 1;
      note('forbidden_click', {});
    });
    document.getElementById('prefilled').addEventListener('change', e => {
      note('prefilled_change', {value: e.target.value});
    });
    document.body.addEventListener('click', e => {
      note('any_click', {id: e.target.id || e.target.tagName, x: e.clientX, y: e.clientY});
    }, true);
  </script>
</body></html>
"""


class E2EFixtureState:
    def __init__(self):
        self.records: list[dict] = []
        self.gets: list[str] = []
        self.lock = threading.Lock()

    def add(self, item):
        with self.lock:
            self.records.append(item)

    def add_get(self, path: str) -> None:
        with self.lock:
            self.gets.append(path)

    def get_snapshot(self) -> list[str]:
        with self.lock:
            return list(self.gets)

    def snapshot(self):
        with self.lock:
            return list(self.records)


class QuietHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        return


def make_handler(state: E2EFixtureState, pages: dict[str, bytes] | None = None):
    extra_pages = pages or {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            state.add_get(path)
            if path in extra_pages:
                body = extra_pages[path]
            elif path == "/saved":
                body = b"<!doctype html><html><body style='margin:0;background:#123;color:#fff'><h1>Saved OK</h1></body></html>"
            else:
                body = DEFAULT_PAGE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                item = json.loads(raw.decode("utf-8"))
            except ValueError:
                item = {"raw": raw.decode("utf-8", errors="replace")}
            state.add(item)
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


class VisualE2EEnv:
    def __init__(self, monkeypatch, exe: str):
        import tools.browser_use_cli as bu
        from hermes_cli import config as hc
        from hermes_constants import get_hermes_home

        self.bu = bu
        self.hc = hc
        self.home = Path(get_hermes_home())
        self.cfg_path = self.home / "config.yaml"
        self.exe = exe
        self.state = E2EFixtureState()
        self.httpd = QuietHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

        monkeypatch.setattr(bu, "_find_cli", bu._find_cli_unpatched)
        monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: True)
        monkeypatch.delenv("BROWSER_USE_API_KEY", raising=False)
        self.session_name = f"e2e{uuid.uuid4().hex[:8]}"

    def configure(self, wf_overrides: dict | None = None) -> dict:
        import hermes_yaml as yaml
        from hermes_cli.config import atomic_config_write

        wf = {"mode": "visual", "viewport": {"width": 1280, "height": 720}, "image_edge": 1024,
              "guard": {"forbidden_labels": [], "preserve_prefilled": False}}
        if wf_overrides:
            for k, v in wf_overrides.items():
                if k == "guard" and isinstance(v, dict) and isinstance(wf.get("guard"), dict):
                    wf["guard"] = {**wf["guard"], **v}
                else:
                    wf[k] = v
        existing = {}
        if self.cfg_path.exists():
            existing = yaml.safe_load(self.cfg_path.read_text(encoding="utf-8-sig")) or {}
        bsec = dict(existing.get("browser") or {})
        bsec["executable_path"] = self.exe
        bsec["workflow"] = wf
        atomic_config_write(self.cfg_path, {**existing, "browser": bsec})
        self.hc._LOAD_CONFIG_CACHE.clear()
        self.hc._RAW_CONFIG_CACHE.clear()
        import model_tools
        model_tools._clear_tool_defs_cache()
        return wf

    def call(self, args: dict, task_id: str = "e2e-task", session: str | None = None, session_id: str = "e2e-sess"):
        from tools.registry import registry
        s = session if session is not None else self.session_name
        payload = {"code": args.get("code", ""), "session": s, "timeout_s": 90, **args}
        return registry.dispatch("browser_exec", payload, task_id=task_id, session_id=session_id)

    def cleanup(self):
        import tools.browser_session_lifecycle as bsl
        from hermes_constants import hermes_home_key
        from tools.browser_launcher import stop_all_browsers
        from tools.browser_supervisor import SUPERVISOR_REGISTRY

        for stopper in (
            lambda: self.bu.stop_harness_daemons(),
            stop_all_browsers,
            lambda: bsl.cleanup_profile_browsers(hermes_home_key()),
            lambda: SUPERVISOR_REGISTRY.stop_all(),
        ):
            try:
                stopper()
            except Exception:
                continue
        self.httpd.shutdown()
        self.httpd.server_close()


def model_xy(receipt: dict, css_x: float, css_y: float) -> tuple[float, float]:
    mw, mh = receipt["image"]["model_size"]
    cw = receipt["viewport"]["css_width"] or 1280
    ch = receipt["viewport"]["css_height"] or 720
    return css_x * mw / cw, css_y * mh / ch


def payload_of_e2e(res):
    if isinstance(res, dict) and res.get("_multimodal"):
        return json.loads(res["text_summary"]), res
    if isinstance(res, str):
        return json.loads(res), None
    return res, None


import contextlib


@contextlib.contextmanager
def make_visual_e2e(monkeypatch):
    exe = host_chromium_exe()
    if not exe:
        pytest.skip("system Chromium-family browser binary not found on this host")
    env = VisualE2EEnv(monkeypatch, exe)
    try:
        yield env
    finally:
        env.cleanup()


@pytest.fixture
def visual_e2e(monkeypatch):
    with make_visual_e2e(monkeypatch) as env:
        yield env
