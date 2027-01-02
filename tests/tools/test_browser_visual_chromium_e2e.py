"""Real Chromium + local http.server P0/P1 acceptance tests (uses shared visual_e2e fixture)."""

from __future__ import annotations

import base64
import hashlib
import io
from pathlib import Path

import pytest
from PIL import Image

from tests.browser_e2e_fixture import make_visual_e2e, model_xy, payload_of_e2e
from tests.waiting import wait_until


@pytest.fixture
def e2e(monkeypatch):
    with make_visual_e2e(monkeypatch) as env:
        yield env


def test_e2e_visual_coordinate_click_model_image_size_and_viewport_change_refusal(e2e):
    e2e.configure()
    p1, env1 = payload_of_e2e(e2e.call({"code": f"# Open page\npage.navigate('{e2e.base_url}/page1')"}))
    assert env1 is not None and env1.get("_multimodal") is True, f"expected first frame multimodal: {str(p1)[:400]}"
    r1 = p1["receipt"]
    assert r1["status"] == "checkpoint"
    assert r1["image"]["model_size"] == [1024, 576]
    assert r1["image"]["original_size"] == [1280, 720]
    assert r1["viewport"]["css_width"] == 1280 and r1["viewport"]["css_height"] == 720

    img_part = next(x for x in env1["content"] if x["type"] == "image_url")["image_url"]["url"]
    embedded = base64.b64decode(img_part.split(",", 1)[1])
    assert list(Image.open(io.BytesIO(embedded)).size) == [1024, 576]
    orig_sha = r1["image"]["sha256"]
    assert Path(r1["image"]["path"]).read_bytes()
    assert hashlib.sha256(Path(r1["image"]["path"]).read_bytes()).hexdigest() == orig_sha

    # Model coordinate for CSS button center (640, 360) -> (512, 288) on 1024x576 model image.
    mx, my = model_xy(r1, 640, 360)
    p2, _env2 = payload_of_e2e(e2e.call({"code": f"# Click Go button\npage.click({mx:.2f}, {my:.2f})"}))
    r2 = p2["receipt"]
    assert r2["commands"] == 1 and r2["status"] == "completed", p2
    found = wait_until(lambda: [r for r in e2e.state.snapshot() if r.get("kind") == "btn_click"], timeout=10)
    assert found, "button click never reached fixture server"
    assert found[0]["x"] == pytest.approx(640, abs=3) and found[0]["y"] == pytest.approx(360, abs=3)

    p3, _ = payload_of_e2e(e2e.call({"code": "cdp('Emulation.setDeviceMetricsOverride', width=1100, height=720, deviceScaleFactor=1, mobile=False)\nprint('resized')\n"}))
    assert "error" not in p3 or "receipt" in p3
    before_clicks = len([r for r in e2e.state.snapshot() if r.get("kind") == "btn_click"])

    p4, _ = payload_of_e2e(e2e.call({"code": f"# Click after resize\npage.click({mx:.2f}, {my:.2f})"}))
    r4 = p4["receipt"]
    assert r4["status"] == "rejected" and r4.get("error_code") == "viewport_changed", p4
    assert r4["commands"] == 0 and r4.get("effect") == "none"
    after_clicks = len([r for r in e2e.state.snapshot() if r.get("kind") == "btn_click"])
    assert after_clicks == before_clicks, "viewport-refused click must not dispatch mouse events"


def test_e2e_frame_reuse_and_unchanged_image_omitted(e2e):
    e2e.configure({"attach_unchanged_image": False})
    _p1, env1 = payload_of_e2e(e2e.call({"code": f"# Open\npage.navigate('{e2e.base_url}/page1')"}))
    assert env1 is not None

    p2, env2 = payload_of_e2e(e2e.call({"code": "# Click inert corner\npage.click(5, 5)"}))
    assert p2["receipt"]["screenshot_unchanged"] is True
    assert env2 is None, "unchanged frame must not re-attach duplicate image by default"

    p3, _ = payload_of_e2e(e2e.call({"code": "# No page actions\nx = 1\nprint('idle')\n"}))
    assert p3["receipt"]["screenshot_reused"] is True and p3["receipt"]["commands"] == 0
