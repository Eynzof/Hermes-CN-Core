"""computer_use action='zoom' — crop + coordinate mapping transform (P-078)."""
from __future__ import annotations

import base64
import json
from io import BytesIO

import pytest

pytest.importorskip("PIL")


def _png(width, height, color=(40, 80, 120)):
    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _clear_state():
    from tools.computer_use import tool as cu_tool
    cu_tool._clear_session_ax_state()


class _FrameBackend:
    def __init__(self, width, height):
        self._last_target = {"pid": 7, "window_id": 9}
        self._last_app = "Demo"
        self.width, self.height = width, height

    def capture(self, mode="som", app=None, pid=None, window_id=None):
        from tools.computer_use.backend import CaptureResult, UIElement
        return CaptureResult(mode=mode, width=self.width, height=self.height,
                             png_b64=_png(self.width, self.height),
                             elements=[UIElement(index=1, role="AXButton", label="Ok", bounds=(0, 0, 10, 10),
                                                 pid=7, window_id=9)])


def test_zoom_before_capture_errors():
    from tools.computer_use import tool as cu_tool
    _clear_state()
    backend = _FrameBackend(200, 100)
    out = json.loads(cu_tool._do_zoom(backend, "zoom", {"region": [0, 0, 10, 10]}, session_id="no-capture"))
    assert "capture first" in out["error"]
    _clear_state()


def test_zoom_returns_crop_and_mapping_transform():
    from tools.computer_use import tool as cu_tool
    _clear_state()
    backend = _FrameBackend(200, 100)
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="z1")
    result = cu_tool._do_zoom(backend, "zoom", {"region": [20, 10, 120, 60]}, session_id="z1")
    assert isinstance(result, dict) and result.get("_multimodal") is True
    summary = json.loads(result["text_summary"])
    assert summary["mode"] == "zoom"
    assert summary["origin_x"] == 20.0 and summary["origin_y"] == 10.0
    assert summary["scale_x"] == 1.0 and summary["scale_y"] == 1.0
    assert summary["crop_size"] == [100, 50]
    assert "window_x = origin_x + zoomed_x * scale_x" in summary["mapping"]
    assert result["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    _clear_state()


def test_zoom_region_out_of_bounds_clamps_or_rejects():
    from tools.computer_use import tool as cu_tool
    _clear_state()
    backend = _FrameBackend(200, 100)
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="z2")
    # Partially out of bounds clamps to the image edge and reports the clamped origin.
    clamped = cu_tool._do_zoom(backend, "zoom", {"region": [150, 0, 999, 50]}, session_id="z2")
    summary = json.loads(clamped["text_summary"])
    assert summary["origin_x"] == 150.0
    assert summary["crop_size"] == [50, 50]
    # Inverted/zero-area region is rejected with a clear error.
    bad = json.loads(cu_tool._do_zoom(backend, "zoom", {"region": [50, 0, 10, 20]}, session_id="z2"))
    assert "error" in bad and "zero" in bad["error"].lower()
    _clear_state()
