"""Visual main-frame model encoding (once), pixel diff and coordinate projection.

Classic mode never calls into this module. Model coordinates map back to CSS via
``model -> original -> CSS`` using the exact pixel size of the encoded model bytes.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageChops

logger = logging.getLogger(__name__)

_CACHE_CAP = 32
_CACHE_BY_KEY: dict[tuple, dict] = {}
_BYTES_BY_MODEL_SHA: dict[str, bytes] = {}


def _cache_put(cache_key: tuple, extra: dict, model_bytes: bytes) -> None:
    if len(_CACHE_BY_KEY) >= _CACHE_CAP:
        oldest = next(iter(_CACHE_BY_KEY))
        old_extra = _CACHE_BY_KEY.pop(oldest)
        old_sha = old_extra.get("model_sha256")
        if old_sha in _BYTES_BY_MODEL_SHA and old_sha != extra["model_sha256"]:
            still_used = any(v.get("model_sha256") == old_sha for v in _CACHE_BY_KEY.values())
            if not still_used:
                _BYTES_BY_MODEL_SHA.pop(old_sha, None)
    _CACHE_BY_KEY[cache_key] = dict(extra)
    _BYTES_BY_MODEL_SHA[extra["model_sha256"]] = model_bytes


def cached_model_bytes(model_sha256: str) -> Optional[bytes]:
    return _BYTES_BY_MODEL_SHA.get(model_sha256)


def _fit_target_size(w: int, h: int, image_edge: int) -> tuple[int, int]:
    edge = int(image_edge or 0)
    if edge <= 0 or max(w, h) <= edge:
        return w, h
    scale = edge / float(max(w, h))
    return max(1, round(w * scale)), max(1, round(h * scale))


def _encode_jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def encode_model_image(raw: bytes, *, image_edge: int = 1024, target_bytes: int = 262144) -> dict:
    """Scale at most once and encode once (PNG preferred; JPEG ladder if over byte budget).

    Returns ``data`` (exact bytes to embed), ``size`` measured by decoding ``data``,
    ``mime`` and ``sha256`` of ``data``. Never calls ``_resize_image_for_vision``.
    """
    src = Image.open(io.BytesIO(raw)).convert("RGB")
    tw, th = _fit_target_size(src.width, src.height, image_edge)
    resized = src.resize((tw, th), Image.Resampling.LANCZOS) if (tw, th) != src.size else src

    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    data, mime = buf.getvalue(), "image/png"

    budget = int(target_bytes or 0)
    if budget > 0 and len(data) > budget:
        data, mime = _encode_under_budget(resized, budget)

    final_size = list(Image.open(io.BytesIO(data)).size)
    return {
        "data": data,
        "size": final_size,
        "mime": mime,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _encode_under_budget(img: Image.Image, budget: int) -> tuple[bytes, str]:
    data = b""
    for q in (90, 80, 70, 60):
        data = _encode_jpeg(img, q)
        if len(data) <= budget:
            return data, "image/jpeg"
    cur = img
    for _ in range(12):
        if len(data) <= budget:
            break
        factor = min(0.85, max(0.4, (budget / float(max(1, len(data)))) ** 0.55))
        nw = max(16, int(cur.width * factor))
        nh = max(16, int(cur.height * factor))
        if (nw, nh) == cur.size:
            nw, nh = max(1, nw - 1), max(1, nh - 1)
        cur = cur.resize((nw, nh), Image.Resampling.LANCZOS)
        data = _encode_jpeg(cur, 60)
    return data, "image/jpeg"


def pixel_sha256(raw: bytes) -> str:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    h = hashlib.sha256(f"{img.width}x{img.height}:".encode("ascii"))
    h.update(img.tobytes())
    return h.hexdigest()


def pixel_diff(before_raw: Optional[bytes], after_raw: Optional[bytes]) -> tuple[dict, bool]:
    """Thresholded (>8 max channel) RGB pixel diff so JPEG re-encoding noise is ignored."""
    if not before_raw or not after_raw:
        return {}, False
    a = Image.open(io.BytesIO(before_raw)).convert("RGB")
    b = Image.open(io.BytesIO(after_raw)).convert("RGB")
    if a.size != b.size:
        return {"image_changed": True, "viewport_changed": True}, True
    diff = ImageChops.difference(a, b)
    r, g, bl = diff.split()
    max_ch = ImageChops.lighter(r, ImageChops.lighter(g, bl))
    bbox = max_ch.point(lambda v: 255 if v > 8 else 0).getbbox()
    changed = bbox is not None
    info: dict[str, Any] = {"image_changed": changed}
    if bbox:
        info["changed_box"] = list(bbox)
    return info, changed


def project_point(x: float, y: float, geom: dict) -> tuple[float, float]:
    """Map model-image pixel (x, y) through original image pixel to CSS pixel."""
    orig_w, orig_h = geom["orig_size"]
    model_w, model_h = geom["model_size"]
    css_w, css_h = geom["css_viewport"]
    scale_x = css_w / float(orig_w)
    scale_y = css_h / float(orig_h)
    return x * (orig_w / float(model_w)) * scale_x, y * (orig_h / float(model_h)) * scale_y


def geometry_summary(meta: dict, *, pinned: bool) -> dict:
    return {
        "css_width": meta.get("css_width"),
        "css_height": meta.get("css_height"),
        "dpr": meta.get("dpr", 1),
        "pinned": bool(pinned),
    }


def prepare_model_frame(flow_dir: Any, orig_path: Any, meta: dict, *,
                        image_edge: int = 1024, target_bytes: int = 262144,
                        frame_seq: int = 1, meta_path: Any = None) -> dict:
    """Validate a fresh raw frame, compute hashes/pixel geometry and cache model bytes once."""
    from tools.browser_use_flow_io import atomic_write_json

    p = Path(orig_path)
    raw = p.read_bytes()
    pil_img = Image.open(io.BytesIO(raw))
    orig_size = [pil_img.size[0], pil_img.size[1]]
    orig_sha = hashlib.sha256(raw).hexdigest()
    key = (orig_sha, int(image_edge or 0), int(target_bytes or 0))
    extra = _CACHE_BY_KEY.get(key)
    if not extra or extra["model_sha256"] not in _BYTES_BY_MODEL_SHA:
        enc = encode_model_image(raw, image_edge=image_edge, target_bytes=target_bytes)
        model_sha = hashlib.sha256(enc["data"]).hexdigest()
        extra = {"model_size": list(enc["size"]), "model_sha256": model_sha, "mime": enc["mime"]}
        _cache_put(key, extra, enc["data"])

    css_w, css_h = meta.get("css_width"), meta.get("css_height")
    enriched = {
        **dict(meta),
        "path": str(p),
        "sha256": orig_sha,
        "pixel_sha256": pixel_sha256(raw),
        "orig_size": orig_size,
        "model_size": list(extra["model_size"]),
        "model_sha256": extra["model_sha256"],
        "mime": extra["mime"],
        "css_viewport": [css_w, css_h],
        "coordinate_mapping": {
            "scale_x": (float(css_w) / orig_size[0]) if css_w and orig_size[0] else 1.0,
            "scale_y": (float(css_h) / orig_size[1]) if css_h and orig_size[1] else 1.0,
        },
        "captured_at": float(meta.get("captured_at") or time.time()),
        "frame_seq": int(frame_seq),
    }
    out_meta = Path(meta_path) if meta_path else p.parent / f"frame-{int(frame_seq):04d}.json"
    atomic_write_json(out_meta, enriched)
    return enriched
