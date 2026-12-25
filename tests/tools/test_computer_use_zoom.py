"""Behavior contracts for computer_use action='zoom' — crop and coordinate mapping (P-177)."""
from __future__ import annotations

import base64
import json
from io import BytesIO

import pytest

pytest.importorskip("PIL")

from tools.computer_use import ax_diff
from tools.computer_use import tool as cu_tool
from tools.computer_use.backend import CaptureResult, UIElement


def _png(width: int, height: int, color: tuple[int, int, int] = (40, 80, 120)) -> str:
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _FrameBackend:
    def __init__(self, img_w: int, img_h: int, *, win_w: int | None = None, win_h: int | None = None):
        self._last_target = {"pid": 7, "window_id": 9}
        self._last_app = "Demo"
        self.img_w = img_w
        self.img_h = img_h
        self.win_w = win_w or img_w
        self.win_h = win_h or img_h

    def capture(self, mode="som", app=None, pid=None, window_id=None):
        return CaptureResult(
            mode=mode,
            width=self.win_w,
            height=self.win_h,
            png_b64=_png(self.img_w, self.img_h),
            elements=[
                UIElement(index=1, role="AXButton", label="Ok", bounds=(0, 0, 10, 10), pid=7, window_id=9),
            ],
        )


def test_zoom_before_capture_returns_error():
    ax_diff.clear_session_ax_state()
    backend = _FrameBackend(200, 100)
    out = json.loads(cu_tool._dispatch(backend, "zoom", {"region": [0, 0, 10, 10]}, session_id="no-cap"))
    assert "capture first" in out["error"]
    ax_diff.clear_session_ax_state()


def test_zoom_returns_crop_and_exact_mapping_transform():
    ax_diff.clear_session_ax_state()
    backend = _FrameBackend(200, 100)
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="z1")

    result = cu_tool._dispatch(backend, "zoom", {"region": [20, 10, 120, 60]}, session_id="z1")
    assert isinstance(result, dict) and result.get("_multimodal") is True
    summary = json.loads(result["text_summary"])
    assert summary["mode"] == "zoom"
    assert summary["origin_x"] == 20.0 and summary["origin_y"] == 10.0
    assert summary["scale_x"] == 1.0 and summary["scale_y"] == 1.0
    assert summary["crop_size"] == [100, 50]
    assert "window_x = origin_x + zoomed_x * scale_x" in summary["mapping"]
    assert result["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    ax_diff.clear_session_ax_state()


def test_zoom_maps_hidpi_image_back_to_window_coordinates():
    """2x HiDPI image (400x200 px for a 200x100 window): zooming [20, 10, 120, 60] crops 200x100 px with scale 0.5."""
    ax_diff.clear_session_ax_state()
    backend = _FrameBackend(400, 200, win_w=200, win_h=100)
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="z-hidpi")

    result = cu_tool._dispatch(backend, "zoom", {"region": [20, 10, 120, 60]}, session_id="z-hidpi")
    summary = json.loads(result["text_summary"])
    assert summary["origin_x"] == 20.0 and summary["origin_y"] == 10.0
    assert summary["crop_size"] == [200, 100]
    assert summary["scale_x"] == 0.5 and summary["scale_y"] == 0.5
    # A point at zoomed (100, 50) maps to window (70, 35) — the exact center of [20, 10, 120, 60].
    assert summary["origin_x"] + 100 * summary["scale_x"] == 70.0
    assert summary["origin_y"] + 50 * summary["scale_y"] == 35.0
    ax_diff.clear_session_ax_state()


def test_zoom_clamps_partial_oob_and_rejects_inverted_or_mismatched_window():
    ax_diff.clear_session_ax_state()
    backend = _FrameBackend(200, 100)
    cu_tool._do_capture(backend, "capture", {"mode": "som"}, session_id="z2")

    clamped = cu_tool._dispatch(backend, "zoom", {"region": [150, 0, 999, 50]}, session_id="z2")
    summary = json.loads(clamped["text_summary"])
    assert summary["origin_x"] == 150.0
    assert summary["crop_size"] == [50, 50]

    bad_inv = json.loads(cu_tool._dispatch(backend, "zoom", {"region": [50, 0, 10, 20]}, session_id="z2"))
    assert "error" in bad_inv and "zero" in bad_inv["error"].lower()

    bad_args = json.loads(cu_tool._dispatch(backend, "zoom", {"region": [1, 2, 3]}, session_id="z2"))
    assert "error" in bad_args

    wrong_win = json.loads(
        cu_tool._dispatch(backend, "zoom", {"region": [0, 0, 50, 50], "window_id": 999}, session_id="z2")
    )
    assert "capture first" in wrong_win["error"]
    ax_diff.clear_session_ax_state()
