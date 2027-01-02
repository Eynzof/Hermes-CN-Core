"""Stdlib-only ``page.ctx`` MutableMapping (serialized into the child preamble)."""

from __future__ import annotations

import json as _json
from collections.abc import MutableMapping as _MutableMapping


class PbCtx(_MutableMapping):
    """Model-writable mapping with host-owned read-only keys and strict limits."""

    def __init__(self, initial: dict | None, host_reserved: dict | None):
        self._data = dict(initial or {})
        self._host = dict(host_reserved or {})
        self._check_limits(self._data)

    @staticmethod
    def _reserved():
        return ("budget", "frame_sha256", "url", "viewport", "progress", "handoff", "recovery")

    def _check_limits(self, data: dict) -> None:
        if len(data) > 128:
            raise ValueError("page.ctx exceeds 128 model keys")
        try:
            text = _json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError("page.ctx values must be JSON-serializable without NaN") from None
        if len(text.encode("utf-8")) > 16384:
            raise ValueError("page.ctx exceeds 16384 UTF-8 JSON bytes (16 KiB)")

    def __getitem__(self, key):
        if key in self._data:
            return _json.loads(_json.dumps(self._data[key]))
        if key in self._host:
            return _json.loads(_json.dumps(self._host[key]))
        raise KeyError(key)

    def __setitem__(self, key, value):
        if key in self._reserved():
            raise PermissionError(f"page.ctx key {key!r} is host-owned and read-only")
        if not isinstance(key, str):
            raise ValueError("page.ctx keys must be strings")
        candidate = dict(self._data)
        candidate[key] = value
        self._check_limits(candidate)
        self._data[key] = value

    def __delitem__(self, key):
        raise PermissionError("page.ctx keys cannot be deleted")

    def pop(self, key, *args):
        raise PermissionError("page.ctx keys cannot be deleted (pop disabled)")

    def popitem(self):
        raise PermissionError("page.ctx keys cannot be deleted (popitem disabled)")

    def clear(self):
        raise PermissionError("page.ctx keys cannot be deleted (clear disabled)")

    def __iter__(self):
        seen = list(self._data.keys())
        for k in self._host:
            if k not in self._data:
                seen.append(k)
        return iter(seen)

    def __len__(self):
        return len(set(self._data) | set(self._host))

    def model_items(self) -> dict:
        return dict(self._data)
