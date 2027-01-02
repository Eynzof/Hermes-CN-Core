"""Stdlib main-frame capture inside child bootstrap ``finally`` (no extra process)."""

from __future__ import annotations

import base64 as _base64
import os as _os
import time as _time

from tools.browser_use_pb_util import GEOM_EXPR, _pb_log, _pb_write_json_atomic


def pb_capture_main_frame(rt) -> None:
    """Capture one raw viewport screenshot + CSS geometry into cfg paths, never raising."""
    cfg = rt.cfg
    ext = "png"
    raw = None
    try:
        r = rt.cdp("Page.captureScreenshot", format="png", captureBeyondViewport=False, _response_timeout=10.0)
        raw = _base64.b64decode(r["data"])
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        _pb_log.debug("png capture failed, falling back to jpeg: %s", exc, exc_info=True)
    if raw is None:
        outer_left = max(5.0, (getattr(rt, "outer_end_epoch", 0.0) - _time.time()) - 5.0)
        jpeg_to = min(60.0, outer_left)
        try:
            r2 = rt.cdp("Page.captureScreenshot", format="jpeg", quality=90, captureBeyondViewport=False,
                        _response_timeout=jpeg_to)
            raw = _base64.b64decode(r2["data"])
            ext = "jpg"
        except (OSError, RuntimeError, ValueError, KeyError) as exc2:
            rt.frame_error = f"screenshot capture failed: {type(exc2).__name__}"
            _pb_log.debug("jpeg capture fallback failed: %s", exc2, exc_info=True)
            return

    orig_path = f"{cfg['frame_base']}.{ext}"
    try:
        _os.makedirs(_os.path.dirname(orig_path), exist_ok=True)
        with open(orig_path, "wb") as f:
            f.write(raw)
    except OSError as exc:
        rt.frame_error = f"screenshot write failed: {type(exc).__name__}"
        return

    g = {}
    try:
        val = rt.js(GEOM_EXPR)
        if isinstance(val, dict):
            g = val
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        _pb_log.debug("frame geometry js read failed: %s", exc, exc_info=True)
    vp_cfg = cfg.get("viewport") or {}
    cw = float(g.get("width") or vp_cfg.get("width") or 1280)
    ch = float(g.get("height") or vp_cfg.get("height") or 720)
    dpr = float(g.get("dpr") or cfg.get("device_scale_factor") or 1)
    url = str(g.get("url") or rt.current_url_override or "")
    rt.measured_geometry = {"width": cw, "height": ch, "dpr": dpr, "url": url}
    rt.frame_meta = {
        "path": orig_path, "css_width": cw, "css_height": ch, "dpr": dpr,
        "url": url, "captured_at": _time.time(), "pinned": bool(rt.pin_applied),
    }
    rt.frame_captured = True
    meta_out = dict(rt.frame_meta)
    meta_out["pinned"] = bool(rt.pin_applied)
    meta_path = cfg.get("frame_meta_path")
    if meta_path:
        try:
            _pb_write_json_atomic(meta_path, meta_out)
        except OSError:
            _pb_log.debug("frame meta write failed", exc_info=True)
