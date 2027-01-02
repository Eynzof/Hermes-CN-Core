"""Rendered preamble + bootstrap executed in a real child Python process."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.browser_flow_testkit import FAKE_HARNESS_DRIVER, read_fake_state, write_fake_state
from tools.browser_use_preamble import render_preamble


def _make_cfg(tmp_path: Path, state_path: Path, **overrides) -> dict:
    cfg = {
        "flow_dir": str(tmp_path),
        "code_path": str(tmp_path / "batches" / "batch-0001.code.py"),
        "batch_json_path": str(tmp_path / "batches" / "batch-0001.json"),
        "batch_partial_json_path": str(tmp_path / "batches" / "batch-0001.partial.json"),
        "ctx_path": str(tmp_path / "ctx.json"),
        "page_state_path": str(tmp_path / "page_state.json"),
        "frame_base": str(tmp_path / "frames" / "frame-0001.orig"),
        "frame_meta_path": str(tmp_path / "frames" / "frame-0001.json"),
        "frame_seq": 1,
        "prev_frame": {"sha256": "a" * 64, "url": "http://127.0.0.1:8765/start",
                       "orig_size": [1280, 720], "model_size": [1280, 720], "css_viewport": [1280, 720],
                       "captured_at": 1e12},
        "prev_readback": {},
        "coordinate_mode": "css",
        "pin_viewport": False,
        "viewport": {"width": 1280, "height": 720},
        "device_scale_factor": 1,
        "capture_frame": True,
        "force_initial_frame": True,
        "deadline_s": 30.0,
        "gate": None,
        "guard": {"forbidden_labels": [], "preserve_prefilled": False, "script": None},
        "upload_ledger": False,
        "max_upload_mb": 100,
        "page_budget": None,
        "max_requests": 0,
    }
    cfg.update(overrides)
    for k in ("ctx_path", "page_state_path"):
        p = Path(cfg[k])
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{}", encoding="utf-8")
    Path(cfg["code_path"]).parent.mkdir(parents=True, exist_ok=True)
    return cfg


def _run_stdin_script(tmp_path: Path, state_path: Path, code: str, **cfg_overrides):
    """Execute model code under the real rendered preamble+bootstrap in a fresh subprocess
    using the fake harness driver globals (mimics browser_harness.run exec(code, globals()))."""
    cfg = _make_cfg(tmp_path, state_path, **cfg_overrides)
    Path(cfg["code_path"]).write_text(code, encoding="utf-8")
    stdin_text = render_preamble(cfg)

    # Driver: prepare fake helpers in globals then exec stdin like browser_harness.run does.
    driver_path = tmp_path / "fake_harness_run.py"
    driver_path.write_text(
        "import sys, json, os\n"
        f"_state_path = {str(state_path)!r}\n"
        + _HELPER_DEFS
        + "\n_g = globals()\n_stdin = sys.stdin.read()\nexec(_stdin, _g)\n",
        encoding="utf-8",
    )
    proc = subprocess.run([sys.executable, str(driver_path)], input=stdin_text, check=False,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
    return proc, cfg


_HELPER_DEFS = r"""
import base64, io
from PIL import Image

def _load():
    with open(_state_path, "r", encoding="utf-8") as f:
        return json.load(f)

def _save(st):
    with open(_state_path, "w", encoding="utf-8") as f:
        json.dump(st, f)

def cdp(method, session_id=None, _response_timeout=5.0, **params):
    st = _load()
    if method == "Page.captureScreenshot":
        img = Image.new("RGB", (st.get("vw", 1280), st.get("vh", 720)), tuple(st.get("bg", [30, 60, 90])))
        b = io.BytesIO(); img.save(b, format="PNG")
        return {"data": base64.b64encode(b.getvalue()).decode()}
    if method == "Page.navigate":
        st["url"] = params.get("url"); _save(st); return {}
    if method == "Input.dispatchMouseEvent":
        if params.get("type") == "mousePressed":
            st.setdefault("clicks_css", []).append([params.get("x"), params.get("y")])
            _save(st)
        return {}
    if method == "Input.insertText":
        st.setdefault("inserted", []).append(params.get("text")); _save(st); return {}
    _save(st)
    return {}

def js(expr, target_id=None):
    st = _load()
    if "visualViewport" in expr:
        return {"width": st.get("vw", 1280), "height": st.get("vh", 720), "dpr": 1, "url": st.get("url")}
    if "location.href" in expr:
        return st.get("url")
    return None

def press_key(key, modifiers=0):
    st = _load(); st.setdefault("keys", []).append([key, modifiers]); _save(st)

def current_tab():
    return {"targetId": "t1"}
"""


def test_uncaught_value_error_still_writes_report_and_main_frame(tmp_path):
    state = write_fake_state(tmp_path, url="http://127.0.0.1:8765/a")
    proc, cfg = _run_stdin_script(tmp_path, state, "x = 1\nraise ValueError('boom')\n")
    assert proc.returncode == 1, proc.stderr
    rep = json.loads(Path(cfg["batch_json_path"]).read_text(encoding="utf-8"))
    assert rep["report_complete"] is True
    assert Path(cfg["frame_base"] + ".png").exists()
    assert "boom" in (rep.get("error") or "") or rep.get("error")


def test_sys_exit_codes_and_checkpoint_exit_zero(tmp_path):
    for n in range(3):
        sub = tmp_path / f"case{n}"
        sub.mkdir()
        state = write_fake_state(sub, name=f"s{n}.json")
        if n == 0:
            code, expected_rc = "sys.exit(0)\n", 0
        elif n == 1:
            code, expected_rc = "sys.exit(3)\n", 3
        else:
            code, expected_rc = "page.checkpoint()\n", 0
        proc, cfg = _run_stdin_script(sub, state, code)
        assert proc.returncode == expected_rc, f"case {n}: rc={proc.returncode} stderr={proc.stderr}"
        rep = json.loads(Path(cfg["batch_json_path"]).read_text(encoding="utf-8"))
        assert rep["report_complete"] is True
        if n == 2:
            assert rep["checkpoint"] is True


def test_scroll_and_navigate_end_batch_and_do_not_run_following_code(tmp_path):
    state = write_fake_state(tmp_path, url="http://127.0.0.1:8765/a")
    # scroll raises Checkpoint; lines after it never execute.
    code = "page.scroll(100, 100, dy=200)\npage.click(10, 10)\n"
    proc, cfg = _run_stdin_script(tmp_path, state, code, gate="127.0.0.1:1:deadbeef")
    assert proc.returncode == 0, proc.stderr
    rep = json.loads(Path(cfg["batch_json_path"]).read_text(encoding="utf-8"))
    assert rep["checkpoint"] is True and rep["commands"] == 1
    st = read_fake_state(state)
    assert st.get("clicks_css", []) == [], "code after scroll Checkpoint must not run"


def test_checkpoint_not_swallowed_by_model_except_exception(tmp_path):
    state = write_fake_state(tmp_path, url="http://127.0.0.1:8765/a")
    code = "try:\n    page.checkpoint()\nexcept Exception:\n    raise RuntimeError('swallowed')\n"
    proc, cfg = _run_stdin_script(tmp_path, state, code)
    assert proc.returncode == 0
    rep = json.loads(Path(cfg["batch_json_path"]).read_text(encoding="utf-8"))
    assert rep["checkpoint"] is True and not rep.get("error")


def test_ctx_persists_across_real_child_runs_and_reserved_untouched(tmp_path):
    state = write_fake_state(tmp_path, url="http://127.0.0.1:8765/a")
    proc1, cfg1 = _run_stdin_script(tmp_path, state, "page.ctx['counter'] = 41\n")
    assert proc1.returncode == 0
    ctx_saved = json.loads(Path(cfg1["ctx_path"]).read_text(encoding="utf-8"))
    assert ctx_saved["counter"] == 41 and "url" not in ctx_saved

    sub2 = tmp_path / "second"
    sub2.mkdir()
    (sub2 / "ctx.json").write_text(json.dumps(ctx_saved), encoding="utf-8")
    proc2, cfg2 = _run_stdin_script(sub2, state, "page.ctx['counter'] = page.ctx['counter'] + 1\n")
    assert proc2.returncode == 0
    assert json.loads(Path(cfg2["ctx_path"]).read_text(encoding="utf-8"))["counter"] == 42


def test_partial_report_flushed_before_action_dispatch_and_sigkill_detection(tmp_path):
    # Helper hangs forever during click dispatch; partial file must already contain started record (ok=None),
    # and killing the child leaves that evidence intact.
    state = write_fake_state(tmp_path, url="http://127.0.0.1:8765/a")
    cfg = _make_cfg(tmp_path, state)
    cfg["prev_frame"] = None
    cfg["force_initial_frame"] = False
    cfg["capture_frame"] = True
    Path(cfg["code_path"]).write_text("page.click(50, 50)\n", encoding="utf-8")

    driver_path = tmp_path / "hanging_harness.py"
    driver_path.write_text(
        "import sys, time\n"
        "def cdp(method, session_id=None, _response_timeout=5.0, **kw):\n"
        "    if method == 'Input.dispatchMouseEvent':\n"
        "        import threading\n"
        "        threading.Event().wait(30)\n"
        "    return {}\n"
        "def js(expr, target_id=None):\n"
        "    return {'width': 1280, 'height': 720, 'dpr': 1, 'url': 'http://127.0.0.1:8765/a'}\n"
        "def press_key(key, modifiers=0): pass\n"
        "def current_tab(): return {'targetId': 't1'}\n"
        "_g = globals()\nexec(sys.stdin.read(), _g)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen([sys.executable, str(driver_path)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace")
    proc.stdin.write(render_preamble(cfg))
    proc.stdin.close()
    try:
        partial_path = Path(cfg["batch_partial_json_path"])
        from tests.waiting import wait_until
        found = wait_until(lambda: partial_path.exists() and _has_started(partial_path), timeout=15.0)
        assert found, "partial report with started dispatch record was not flushed before CDP call"
        proc.kill()
        proc.wait(timeout=10)
        rep = json.loads(partial_path.read_text(encoding="utf-8"))
        unfinished = [r for r in rep["dispatch_records"] if r.get("ok") is not True]
        assert unfinished and rep["commands"] == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def _has_started(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(r.get("ok") is not True for r in data.get("dispatch_records", []))


def test_internal_deadline_raises_deadline_exit_124(tmp_path):
    state = write_fake_state(tmp_path, url="http://127.0.0.1:8765/a")
    proc, cfg = _run_stdin_script(tmp_path, state, "page.wait(5)\n", deadline_s=0.6, capture_frame=False)
    assert proc.returncode == 124, f"rc={proc.returncode} stderr={proc.stderr}"
    rep = json.loads(Path(cfg["batch_json_path"]).read_text(encoding="utf-8"))
    assert rep["deadline"] is True and rep["report_complete"] is True
