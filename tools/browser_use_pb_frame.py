"""Stdlib main-frame capture inside child bootstrap ``finally`` (no extra process)."""

from __future__ import annotations

import base64 as _base64
import os as _os
import time as _time

from tools.browser_use_pb_util import GEOM_EXPR, _pb_log, _pb_write_json_atomic


def pb_capture_main_frame(rt) -> None:
    """Capture one raw viewport screenshot + CSS geometry into cfg paths, never raising."""
    cfg = rt.cfg
    budget_left = max(0.5, float(getattr(rt, "deadline", 0) or 0) - _time.monotonic()) if getattr(rt, "deadline", None) else 12.0
    cap_deadline = _time.monotonic() + max(2.0, min(14.0, budget_left))

    def _activate_owned():
        if not cfg.get("activate_for_capture"):
            return
        fn = rt.helpers.get("current_tab")
        if not callable(fn):
            return
        try:
            tab = fn() or {}
            tid = tab.get("targetId") or tab.get("id")
            if tid:
                rt.cdp("Target.activateTarget", targetId=tid,
                       _response_timeout=max(0.5, min(3.0, cap_deadline - _time.monotonic())))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return

    raw = None
    ext = "png"
    last_type = "RuntimeError"
    _activate_owned()
    for attempt in range(6):
        remaining = cap_deadline - _time.monotonic()
        if remaining <= 0.1 and attempt > 0:
            break
        fmt = "png" if attempt < 4 else "jpeg"
        params = {"format": fmt, "captureBeyondViewport": False,
                  "_response_timeout": max(0.5, min(4.0, remaining))}
        if fmt == "jpeg":
            params["quality"] = 90
        try:
            r = rt.cdp("Page.captureScreenshot", **params)
            data = r.get("data") if isinstance(r, dict) else None
            candidate = _base64.b64decode(data) if isinstance(data, str) and data else None
            if candidate:
                raw = candidate
                ext = "png" if fmt == "png" else "jpg"
                break
            last_type = "ValueError"
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            last_type = type(exc).__name__
            _pb_log.debug("screenshot attempt %s failed (%s)", attempt, last_type)
        if attempt < 5:
            _time.sleep(min(0.25, max(0.02, cap_deadline - _time.monotonic())))
            _activate_owned()

    if raw is None:
        rt.frame_error = f"screenshot capture failed: {last_type}"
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
