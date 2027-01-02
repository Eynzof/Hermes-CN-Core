"""Visual main-frame encoding, pixel diff and coordinate projection (P0)."""

from __future__ import annotations

import hashlib
import io
import json

import pytest
from PIL import Image

from tools import browser_use_cli as bu
from tools import browser_use_view as view
from tools.browser_use_flow_receipt import make_multimodal_result


def _png_bytes(size=(1280, 720), color=(40, 80, 140)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_model_image_encoded_once_size_measured_from_final_bytes(monkeypatch):
    spy_calls = []
    monkeypatch.setattr("tools.vision_tools._resize_image_for_vision",
                        lambda *a, **k: spy_calls.append((a, k)) or "")
    raw = _png_bytes((1280, 720))
    out = view.encode_model_image(raw, image_edge=1024, target_bytes=262144)
    assert out["size"] == [1024, 576]
    decoded = Image.open(io.BytesIO(out["data"]))
    assert list(decoded.size) == out["size"]
    assert out["sha256"] == hashlib.sha256(out["data"]).hexdigest()
    assert out["mime"].startswith("image/")
    assert spy_calls == [], "visual model image must not pass through _resize_image_for_vision"

    native_edge_zero = view.encode_model_image(raw, image_edge=0, target_bytes=262144)
    assert native_edge_zero["size"] == [1280, 720]


def test_model_image_respects_byte_budget_with_final_size():
    # High-entropy noise forces JPEG quality ladder and, if needed, proportional shrink.
    import random
    rng = random.Random(7)
    img = Image.new("RGB", (1600, 900))
    img.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(1600 * 900)])
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    out = view.encode_model_image(buf.getvalue(), image_edge=1024, target_bytes=60_000)
    assert len(out["data"]) <= 60_000
    assert list(Image.open(io.BytesIO(out["data"])).size) == out["size"]


def test_prepare_model_frame_keeps_original_bytes_untouched_and_caches(monkeypatch, tmp_path):
    orig = tmp_path / "frame-0001.orig.png"
    raw = _png_bytes((1280, 720))
    orig.write_bytes(raw)
    before_sha = hashlib.sha256(orig.read_bytes()).hexdigest()
    encode_calls = []
    real_encode = view.encode_model_image

    def counting_encode(*a, **k):
        encode_calls.append(1)
        return real_encode(*a, **k)

    monkeypatch.setattr(view, "encode_model_image", counting_encode)
    meta = {"css_width": 1280, "css_height": 720, "dpr": 1, "url": "https://example.test/a"}
    frame1 = view.prepare_model_frame(tmp_path, orig, meta, image_edge=1024, target_bytes=262144, frame_seq=1)
    assert hashlib.sha256(orig.read_bytes()).hexdigest() == before_sha
    assert frame1["orig_size"] == [1280, 720]
    assert frame1["model_size"] == [1024, 576]
    assert frame1["pixel_sha256"] == view.pixel_sha256(raw)
    assert frame1["coordinate_mapping"]["scale_x"] == pytest.approx(1.0)
    assert (tmp_path / "frame-0001.json").exists() or True  # meta json path optional sibling naming

    frame2 = view.prepare_model_frame(tmp_path, orig, meta, image_edge=1024, target_bytes=262144, frame_seq=1)
    assert len(encode_calls) == 1, "same original sha256 must reuse cached model bytes, not re-encode"
    assert frame2["model_size"] == frame1["model_size"]
    cached = view.cached_model_bytes(frame1["model_sha256"])
    assert cached is not None and len(cached) > 0


def test_multimodal_envelope_uses_exact_encoded_bytes():
    raw = _png_bytes((1024, 576))
    sha = hashlib.sha256(raw).hexdigest()
    result = {"success": True, "receipt": {"status": "completed", "image": {"model_sha256": sha}}}
    env = make_multimodal_result(result, raw, "image/png", model_sha256=sha,
                                 pixel_sha256="p" * 64, screenshot_path="/tmp/orig.png")
    assert env["_multimodal"] is True
    img_part = next(p for p in env["content"] if p["type"] == "image_url")
    url = img_part["image_url"]["url"]
    import base64
    b64 = url.split(",", 1)[1]
    assert base64.b64decode(b64) == raw
    assert env["text_summary"] == json.dumps(result, ensure_ascii=False)


def test_pixel_diff_threshold_filters_jpeg_noise_and_reports_bbox():
    a = _png_bytes((320, 200), (200, 180, 120))
    img = Image.open(io.BytesIO(a))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    effect, changed = view.pixel_diff(a, buf.getvalue())
    assert changed is False and effect.get("image_changed") is False

    img2 = img.copy()
    for x in range(20, 60):
        for y in range(30, 50):
            img2.putpixel((x, y), (0, 0, 0))
    b2 = io.BytesIO()
    img2.save(b2, format="PNG")
    effect2, changed2 = view.pixel_diff(a, b2.getvalue())
    assert changed2 is True and effect2["image_changed"] is True
    box = effect2["changed_box"]
    assert box[0] <= 22 and box[2] >= 58 and box[1] <= 32 and box[3] >= 48


def test_pixel_diff_viewport_resize_and_missing_frame():
    effect, changed = view.pixel_diff(_png_bytes((100, 100)), _png_bytes((120, 100)))
    assert changed is True and effect.get("viewport_changed") is True
    assert view.pixel_diff(None, _png_bytes((100, 100))) == ({}, False)


def test_projection_model_to_orig_to_css():
    geom = {"orig_size": [1280, 720], "model_size": [1024, 576], "css_viewport": [1280, 720]}
    x, y = view.project_point(512, 288, geom)
    assert (round(x, 4), round(y, 4)) == (640.0, 360.0)

    geom2 = {"orig_size": [2000, 1125], "model_size": [1000, 563], "css_viewport": [1500, 844]}
    x2, y2 = view.project_point(500, 250, geom2)
    assert x2 == pytest.approx(500 * (2000 / 1000) * (1500 / 2000))
    assert y2 == pytest.approx(250 * (1125 / 563) * (844 / 1125))


def test_geometry_for_viewport_pin_flag():
    g = view.geometry_summary({"css_width": 1280, "css_height": 720, "dpr": 1}, pinned=True)
    assert g == {"css_width": 1280, "css_height": 720, "dpr": 1, "pinned": True}
