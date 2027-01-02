"""Single-source SPEC, page.* contract, help, validation, state and ctx."""

from __future__ import annotations

import inspect

import pytest

from tools.browser_use_contract import SPEC, ContractError, format_signature, help_text, validate_args
from tools.browser_use_preamble import make_page_runtime


class FakePageBackend:
    def __init__(self, vw=1280, vh=720):
        self.vw, self.vh = vw, vh
        self.cdp_calls = []
        self.key_calls = []

    def cdp(self, method, _response_timeout=5.0, **params):
        self.cdp_calls.append((method, params))
        if method == "Page.captureScreenshot":
            import base64, io
            from PIL import Image
            b = io.BytesIO()
            Image.new("RGB", (self.vw, self.vh), (50, 90, 120)).save(b, format="PNG")
            return {"data": base64.b64encode(b.getvalue()).decode()}
        if method == "DOM.getNodeForLocation":
            return {"backendNodeId": 11, "nodeId": 12}
        if method == "DOM.describeNode":
            return {"node": {"nodeName": "INPUT", "attributes": ["type", "file"]}}
        if method == "Runtime.evaluate":
            return {"result": {"type": "object", "subtype": "node", "objectId": "obj-fi-1"}}
        if method == "Runtime.callFunctionOn":
            return {"result": {"type": "boolean", "value": bool(getattr(self, "input_multiple", False))}}
        return {}

    def js(self, expr, target_id=None):
        if "visualViewport" in expr and "location.href" in expr:
            return {"width": self.vw, "height": self.vh, "dpr": 1, "url": "https://example.test/page"}
        if "visualViewport" in expr:
            return {"width": self.vw, "height": self.vh}
        if "__hermesBlockedAction" in expr:
            return ""
        return "https://example.test/page"

    def press_key(self, key, modifiers=0):
        self.key_calls.append((key, modifiers))


def _cfg(tmp_path, **overrides):
    cfg = {
        "flow_dir": str(tmp_path),
        "code_path": str(tmp_path / "batch-0001.code.py"),
        "batch_json_path": str(tmp_path / "batch-0001.json"),
        "batch_partial_json_path": str(tmp_path / "batch-0001.partial.json"),
        "ctx_path": str(tmp_path / "ctx.json"),
        "page_state_path": str(tmp_path / "page_state.json"),
        "frame_base": str(tmp_path / "frames" / "frame-0001.orig"),
        "frame_meta_path": str(tmp_path / "frames" / "frame-0001.json"),
        "frame_seq": 1,
        "prev_frame": {
            "sha256": "a" * 64, "url": "https://example.test/page", "path": str(tmp_path / "prev.png"),
            "orig_size": [1280, 720], "model_size": [1024, 576], "css_viewport": [1280, 720],
            "captured_at": 1e12,
        },
        "prev_readback": {},
        "coordinate_mode": "model",
        "pin_viewport": True,
        "viewport": {"width": 1280, "height": 720},
        "device_scale_factor": 1,
        "capture_frame": True,
        "force_initial_frame": False,
        "deadline_s": 60.0,
        "gate": None,
        "guard": {"forbidden_labels": [], "preserve_prefilled": False, "script": None},
        "upload_ledger": False,
        "max_upload_mb": 100,
        "page_budget": {"requests_left": 12, "reserved": 3},
        "max_requests": 150,
        "checkpoint_force_view": False,
    }
    cfg.update(overrides)
    return cfg


def _make_page(tmp_path, backend=None, **cfg_overrides):
    import json
    from pathlib import Path
    cfg = _cfg(tmp_path, **cfg_overrides)
    Path(cfg["page_state_path"]).write_text(json.dumps({
        "progress": {"todo": "step 2", "pending_goals": {"g1": True}},
        "url": "https://example.test/page",
        "viewport": {"css_width": 1280, "css_height": 720, "dpr": 1, "pinned": True},
        "budget": {"requests_left": 12, "reserved": 3},
        "frame_sha256": "a" * 64,
        "readback": {},
    }), encoding="utf-8")
    backend = backend or FakePageBackend()
    helpers = {"cdp": backend.cdp, "js": backend.js, "press_key": backend.press_key}
    rt, page = make_page_runtime(cfg, helpers)
    return rt, page, backend


def test_every_verb_signature_matches_spec_and_help(tmp_path):
    _, page, _ = _make_page(tmp_path)
    expected_verbs = {
        "click", "type_text", "clear_and_type", "fill_texts", "press", "scroll", "drag",
        "wait", "navigate", "dialog", "upload", "readback", "log", "checkpoint", "todo",
        "budget", "help",
    }
    assert set(SPEC) == expected_verbs
    for verb, spec in SPEC.items():
        fn = getattr(page, verb)
        expected_sig = spec["params"]
        sig_obj = inspect.signature(fn)
        assert list(sig_obj.parameters) == list(expected_sig), f"{verb} param order mismatch: {list(sig_obj.parameters)} vs {list(expected_sig)}"
        kw_only = spec.get("kw_only", [])
        for pname, param in sig_obj.parameters.items():
            assert param.kind == (inspect.Parameter.KEYWORD_ONLY if pname in kw_only else inspect.Parameter.POSITIONAL_OR_KEYWORD)
            pspec = expected_sig[pname]
            if "default" in pspec:
                assert param.default == pspec["default"]
            else:
                assert param.default is inspect.Parameter.empty
        text = page.help(verb)
        assert format_signature(verb) in text
        assert help_text(verb, coordinate_mode="model", visual=True) == text
        assert "ref=" not in text and "selector=" not in text


def test_help_index_unknown_topic_and_coordinate_mode(tmp_path):
    _, page, _ = _make_page(tmp_path)
    idx = page.help()
    for verb in SPEC:
        assert verb in idx
    assert "model" in idx and "coordinate" in idx.lower()
    unknown = page.help("does_not_exist")
    assert "does_not_exist" in unknown and "click" in unknown
    assert "layout_sensitive" in page.help("fill_texts")
    assert "SIGKILL" in page.help("ctx") or "timeout" in page.help("ctx").lower()


def test_spec_validator_host_and_page_reject_invalid_calls(tmp_path):
    _, page, backend = _make_page(tmp_path)
    bad_calls = [
        ("click", (), {"x": 10, "y": 10, "ref": "e1"}),
        ("click", (10,), {}),
        ("click", (float("nan"), 10), {}),
        ("click", (10, float("inf")), {}),
        ("click", (-5, 10), {}),
        ("click", (99999, 10), {}),
        ("click", (10, 10), {"button": "side"}),
        ("click", (10, 10), {"count": 0}),
        ("click", (10, 10), {"count": 4}),
        ("click", (10, 10), {"count": True}),
        ("click", (10, 10, "left", 1, "extra"), {}),
        ("type_text", ("x" * 16001,), {}),
        ("type_text", (123,), {}),
        ("clear_and_type", (10, 10), {}),
        ("press", ("x" * 65,), {}),
        ("press", ("a\nb",), {}),
        ("wait", (10.5,), {}),
        ("wait", (-1,), {}),
        ("scroll", (10, 10), {"dx": 0, "dy": 0}),
        ("scroll", (10, 10), {"dy": 10001}),
        ("navigate", ("",), {}),
        ("todo", ("t" * 481,), {}),
    ]
    for verb, args, kwargs in bad_calls:
        with pytest.raises(ContractError):
            validate_args(verb, args, kwargs)
        before_cdp = len(backend.cdp_calls)
        with pytest.raises(page.Refused) as exc_info:
            getattr(page, verb)(*args, **kwargs)
        assert exc_info.value.code == "invalid_args"
        assert len(backend.cdp_calls) == before_cdp, f"{verb} dispatched despite invalid args"
    # Geometry-dependent bound on page (model width 1024 -> max 2048) also refuses without CDP dispatch.
    with pytest.raises(page.Refused):
        page.click(3000, 10)


def test_coordinate_projection_and_viewport_change_refusal(tmp_path):
    # CSS 1280x720, model 1024x576: model (512, 288) -> CSS (640, 360)
    rt, page, backend = _make_page(tmp_path)
    page.click(512, 288)
    mouse = [p for m, p in backend.cdp_calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
    assert mouse and round(mouse[0]["x"]) == 640 and round(mouse[0]["y"]) == 360
    rec = rt.report["dispatch_records"]
    assert rec and rec[-1]["ok"] is True and "params" in rec[-1]

    # Viewport width changes by >1px before next click: refuse without dispatching click.
    backend.vw = 1300
    n_mouse_before = len([m for m, _ in backend.cdp_calls if m == "Input.dispatchMouseEvent"])
    with pytest.raises(page.Refused) as exc_info:
        page.click(512, 288)
    assert exc_info.value.code == "viewport_changed"
    n_mouse_after = len([m for m, _ in backend.cdp_calls if m == "Input.dispatchMouseEvent"])
    assert n_mouse_after == n_mouse_before


def test_css_mode_does_not_project_or_refuse_for_model_bounds(tmp_path):
    _, page, backend = _make_page(tmp_path, coordinate_mode="css")
    page.click(100, 120)
    mouse = [p for m, p in backend.cdp_calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
    assert mouse and mouse[-1]["x"] == 100 and mouse[-1]["y"] == 120


def test_navigate_scheme_and_checkpoint_semantics(tmp_path):
    # Without gate (gate=None) navigate fails closed via policy_gate_unavailable Refused; file: refused earlier as unsupported_scheme.
    _rt, page, backend = _make_page(tmp_path)
    for bad in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "data:text/html,hi"):
        with pytest.raises(page.Refused) as e:
            page.navigate(bad)
        assert e.value.code == "unsupported_scheme"
    assert not any(m == "Page.navigate" for m, _ in backend.cdp_calls)
    with pytest.raises(page.Refused) as e2:
        page.navigate("https://example.test/next")
    assert e2.value.code == "policy_gate_unavailable"

    assert not issubclass(page.Checkpoint, Exception)
    with pytest.raises(page.Checkpoint):
        page.checkpoint()
    with pytest.raises(page.Checkpoint):
        try:
            page.checkpoint()
        except Exception:
            pytest.fail("Checkpoint was swallowed by except Exception")


def test_scroll_navigate_checkpoint_via_fake_helpers(tmp_path):
    # Direct _do_scroll calls raise Checkpoint after dispatching wheel
    rt, page, _backend = _make_page(tmp_path)
    with pytest.raises(page.Checkpoint):
        page.scroll(640, 360, dy=300)
    assert rt.report["commands"] == 1
    assert rt.report["checkpoint"] is True
    assert rt.report["needs_view"] is True


def test_ctx_mapping_rules(tmp_path):
    _, page, _ = _make_page(tmp_path)
    ctx = page.ctx
    ctx["mine"] = {"a": 1}
    assert ctx["mine"] == {"a": 1}
    for key in ("budget", "frame_sha256", "url", "viewport", "progress", "handoff", "recovery"):
        with pytest.raises(PermissionError):
            ctx[key] = 123
    with pytest.raises(PermissionError):
        del ctx["mine"]
    with pytest.raises(PermissionError):
        ctx.pop("mine")
    with pytest.raises(PermissionError):
        ctx.clear()
    with pytest.raises(ValueError):
        ctx["bad"] = object()
    with pytest.raises(ValueError):
        ctx["nan"] = float("nan")
    with pytest.raises(ValueError):
        ctx["big"] = "x" * 17000
    for i in range(127):
        ctx[f"k{i}"] = i
    # 128 model keys already stored ("mine" + 127 k*): one more exceeds the 128-key cap.
    with pytest.raises(ValueError):
        ctx["overflow"] = 1


def test_page_state_snapshot_is_copy_and_has_exact_fields(tmp_path):
    _, page, _ = _make_page(tmp_path)
    st = page.state
    assert set(st) == {"progress", "url", "viewport", "budget", "frame_sha256"}
    assert "files" not in st
    st["progress"]["todo"] = "mutated"
    assert page.state["progress"]["todo"] == "step 2"


def test_budget_verb_includes_requests_left_when_configured(tmp_path):
    _, page, _ = _make_page(tmp_path)
    b = page.budget()
    assert b["requests"] == 0 and b["requests_left"] == 12 and b["reserved"] == 3
    _, page2, _ = _make_page(tmp_path, page_budget=None, max_requests=0)
    b2 = page2.budget()
    assert b2 == {"requests": 0}


def test_log_and_todo_limits(tmp_path):
    rt, page, _ = _make_page(tmp_path)
    for i in range(12):
        page.log({"i": i})
    assert len(rt.report["log"]) == 10
    page.log({"s": "x" * 9000})
    assert rt.report["log_truncation"] is True
    page.todo("next")
    assert rt.report["todo_request"] == "next"
