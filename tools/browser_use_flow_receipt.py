"""Receipt assembly, non-empty field trimming and single-encode multimodal envelope."""

from __future__ import annotations

import base64
import json
from typing import Any, Optional

from agent.redact import redact_sensitive_text


def redact_text(text: Any) -> str:
    return redact_sensitive_text(str(text or ""), force=True)


def redact_url(url: Any) -> str:
    if not url:
        return ""
    return redact_sensitive_text(str(url), force=True, redact_url_credentials=True)


def compact_receipt(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if v is None:
            continue
        if isinstance(v, (str, list, dict)) and not v:
            continue
        out[k] = v
    return out


def make_multimodal_result(result: dict, model_bytes: bytes, mime: str, *,
                           model_sha256: str, pixel_sha256: str, screenshot_path: str) -> dict:
    """Embed pre-encoded model bytes verbatim: no second resize or JPEG conversion."""
    text = json.dumps(result, ensure_ascii=False)
    b64 = base64.b64encode(model_bytes).decode("ascii")
    data_url = f"data:{mime};base64,{b64}"
    return {
        "_multimodal": True,
        "text_summary": text,
        "meta": {
            "screenshot_path": screenshot_path,
            "native_vision": True,
            "browser_frame": {"model_sha256": model_sha256, "pixel_sha256": pixel_sha256},
        },
        "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }


def image_receipt_field(frame: Optional[dict], *, coordinate_mode: str = "model") -> Optional[dict]:
    if not isinstance(frame, dict) or not frame.get("path"):
        return None
    return {
        "path": frame.get("path"),
        "sha256": frame.get("sha256"),
        "pixel_sha256": frame.get("pixel_sha256"),
        "model_size": frame.get("model_size"),
        "original_size": frame.get("orig_size"),
        "css_viewport": frame.get("css_viewport"),
        "model_sha256": frame.get("model_sha256"),
        "coordinate_mode": coordinate_mode,
    }


def redact_log_item(item: Any) -> Any:
    """Redact a page.log entry while preserving its JSON type (dict stays dict, str stays str)."""
    if isinstance(item, str):
        return redact_text(item)
    try:
        s = json.dumps(item, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return redact_text(item)
    r = redact_text(s)
    try:
        return json.loads(r)
    except ValueError:
        return r


def build_receipt(**fields) -> dict:
    return compact_receipt(fields)
