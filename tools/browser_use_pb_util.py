"""Pure-stdlib runtime pieces shared by the injected page preamble and host mirror checks.

Every class/function in this module is serialized into the child preamble via
``inspect.getsource``; keep them referencing only builtins, the stdlib aliases
imported below (also emitted in the preamble header), and sibling symbols emitted
alongside them. No Hermes checkout imports may appear inside these definitions.
"""

from __future__ import annotations

import base64 as _base64
import functools as _functools
import hmac as _hmac
import json as _json
import logging as _logging
import math as _math
import os as _os
import re as _re
import socket as _socket
import sys as _sys
import time as _time
import traceback as _traceback
from collections.abc import MutableMapping as _MutableMapping
from urllib.parse import urlsplit as _urlsplit

_pb_log = _logging.getLogger("hermes.browser_use.pb")

GEOM_EXPR = ("({width: visualViewport ? visualViewport.width : innerWidth, "
             "height: visualViewport ? visualViewport.height : innerHeight, "
             "dpr: window.devicePixelRatio || 1, url: location.href})")

PREAMBLE_STDLIB_IMPORTS = """\
import base64 as _base64
import collections as _collections
import contextlib as _contextlib
import functools as _functools
import hashlib as _hashlib
import hmac as _hmac
import json as _json
import logging as _logging
import math as _math
import os as _os
import re as _re
import socket as _socket
import sys as _sys
import time as _time
import traceback as _traceback
from collections.abc import MutableMapping as _MutableMapping
from urllib.parse import urlsplit as _urlsplit
_pb_log = _logging.getLogger("hermes.browser_use.pb")
"""


class PbRefused(Exception):
    """Pre-dispatch refusal: the action was NOT dispatched (effect='none' for itself)."""

    def __init__(self, code: str, message: str = "", result=None):
        super().__init__(message or code)
        self.code = str(code or "refused")
        self.message = str(message or code)
        self.result = result


class PbToolError(Exception):
    """Ordinary page execution error; effect is decided by dispatch_records pairing."""

    def __init__(self, message: str, effect: str | None = None):
        super().__init__(str(message))
        self.effect = effect


class PbDeadline(Exception):
    """Batch internal deadline exceeded."""


class PbCheckpoint(BaseException):
    """End-of-batch checkpoint signal: inherits BaseException so except Exception cannot swallow it."""


def _pb_is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and _math.isfinite(v)


def _pb_write_json_atomic(path: str, data) -> None:
    parent = _os.path.dirname(path)
    if parent:
        _os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{_os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        _json.dump(data, f, ensure_ascii=False)
    _os.replace(tmp, path)


def _pb_read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return _json.load(f)
    except (OSError, ValueError):
        return default


def _pb_bad(msg: str):
    raise PbRefused("invalid_args", msg)


def _v_num(pspec, val):
    if not _pb_is_num(val):
        _pb_bad("expected a finite number")
    if "min" in pspec and val < pspec["min"]:
        _pb_bad("number below minimum")
    if "max" in pspec and val > pspec["max"]:
        _pb_bad("number above maximum")
    return val


def _v_int(pspec, val):
    if type(val) is not int:
        _pb_bad("expected an integer")
    if "min" in pspec and val < pspec["min"]:
        _pb_bad("integer below minimum")
    if "max" in pspec and val > pspec["max"]:
        _pb_bad("integer above maximum")
    return val


def _v_str(pspec, val):
    if not isinstance(val, str):
        _pb_bad("expected a string")
    if pspec.get("non_blank") and not val.strip():
        _pb_bad("string must not be blank")
    if "min_len" in pspec and len(val) < pspec["min_len"]:
        _pb_bad("string shorter than minimum length")
    if "max_len" in pspec and len(val) > pspec["max_len"]:
        _pb_bad("string exceeds maximum length")
    if "enum" in pspec and val not in pspec["enum"]:
        _pb_bad(f"value must be one of {pspec['enum']}")
    if pspec.get("no_ctrl") and any(ord(c) < 32 or ord(c) == 127 for c in val):
        _pb_bad("control characters are not allowed")
    return val


def _v_bool(pspec, val):
    if type(val) is not bool:
        _pb_bad("expected a boolean")
    return val


def _v_opt_bool(pspec, val):
    if val is None:
        return None
    return _v_bool(pspec, val)


def _v_opt_str(pspec, val):
    if val is None:
        return None
    return _v_str(pspec, val)


def _v_str_list(pspec, val):
    if not isinstance(val, list) or not (1 <= len(val) <= pspec.get("max_items", 20)):
        _pb_bad("expected a non-empty list of paths")
    for item in val:
        if not isinstance(item, str) or not item.strip():
            _pb_bad("path list items must be non-empty strings")
    return list(val)


def _pb_check_readback_dict(values):
    if not isinstance(values, dict) or not values:
        _pb_bad("readback must be a non-empty object")
    for key, value in values.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 120:
            _pb_bad("readback labels must be non-blank strings <=120 chars")
        if isinstance(value, str):
            continue
        if isinstance(value, list):
            if len(value) > 200 or not all(isinstance(x, str) for x in value):
                _pb_bad("readback list values must contain <=200 strings")
            continue
        _pb_bad("readback values must be strings or lists of strings")
    try:
        encoded = _json.dumps(values, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        _pb_bad("readback must be JSON-serializable")
    if len(encoded) > 16000:
        _pb_bad("readback exceeds 16000 characters")
    return dict(values)


def _v_readback(pspec, val):
    return _pb_check_readback_dict(val)


def _v_fields(pspec, val):
    if not isinstance(val, list) or not (1 <= len(val) <= 200):
        _pb_bad("fields must be a non-empty list")
    out = []
    for item in val:
        if isinstance(item, dict):
            if set(item) - {"x", "y", "text"} or not {"x", "y", "text"}.issubset(item):
                _pb_bad("field dicts accept only x, y, text")
            item = (item["x"], item["y"], item["text"])
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            _pb_bad("each field must be (x, y, text)")
        x, y, text = item
        _v_num({"min": 0, "max": 16384}, x)
        _v_num({"min": 0, "max": 16384}, y)
        _v_str({"max_len": 16000}, text)
        out.append((x, y, text))
    return out


def _v_any_json(pspec, val):
    try:
        _json.dumps(val, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        _pb_bad("value must be JSON-serializable without NaN/Inf")
    return val


_PB_TYPE_CHECKERS = {
    "num": _v_num, "int": _v_int, "str": _v_str, "bool": _v_bool,
    "optional_bool": _v_opt_bool, "optional_str": _v_opt_str,
    "str_list": _v_str_list, "readback": _v_readback, "fields": _v_fields,
    "any_json": _v_any_json,
}


def _pb_validate_value(name: str, pspec: dict, val):
    checker = _PB_TYPE_CHECKERS.get(pspec.get("type", ""))
    if checker is None:
        _pb_bad(f"unsupported parameter type for {name}")
    return checker(pspec, val)


def _cross_scroll(bound: dict) -> dict:
    if abs(bound["dx"]) > 10000 or abs(bound["dy"]) > 10000:
        _pb_bad("scroll dx/dy must be within +-10000")
    if bound["dx"] == 0 and bound["dy"] == 0:
        _pb_bad("scroll requires dx or dy to be non-zero")
    return bound


_PB_CROSS_CHECKS = {"scroll": _cross_scroll}


def _strict(fn):
    """Validate *args/**kwargs against SPEC before running explicit-signature verb fn."""
    verb = fn.__name__

    @_functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            bound = _pb_validate_args(self._spec, verb, args, kwargs)
            if verb not in ("help", "budget"):
                self._rt.requests_made += 1
            return fn(self, **bound)
        except PbRefused as exc:
            self._rt.record_refusal(exc)
            raise

    return wrapper


def _pb_validate_args(spec: dict, verb: str, args: tuple, kwargs: dict) -> dict:
    entry = spec.get(verb)
    if not isinstance(entry, dict):
        raise PbRefused("invalid_args", f"Unknown page verb {verb!r}")
    params = entry["params"]
    kw_only = entry.get("kw_only", [])
    pos_names = [p for p in params if p not in kw_only]
    if len(args) > len(pos_names):
        raise PbRefused("invalid_args", f"{verb}() takes at most {len(pos_names)} positional arguments ({len(args)} given)")
    bound = {}
    for i, val in enumerate(args):
        name = pos_names[i]
        if name in kwargs:
            _pb_bad(f"{verb}() got multiple values for argument '{name}'")
        bound[name] = val
    for key, val in kwargs.items():
        if key not in params:
            raise PbRefused("invalid_args", f"{verb}() got an unexpected keyword argument {key!r}")
        if key in bound:
            _pb_bad(f"{verb}() got multiple values for argument '{key}'")
        bound[key] = val
    for req in entry.get("required", []):
        if req not in bound:
            _pb_bad(f"{verb}() missing required argument: '{req}'")
    for pname, pspec in params.items():
        if pname not in bound:
            bound[pname] = pspec["default"]
        else:
            bound[pname] = _pb_validate_value(pname, pspec, bound[pname])
    cross = _PB_CROSS_CHECKS.get(verb)
    if cross is not None:
        bound = cross(bound)
    return bound


def _pb_spec_signature(spec: dict, verb: str) -> str:
    entry = spec[verb]
    kw_only = entry.get("kw_only", [])
    parts = []
    star_done = False
    for name, pspec in entry["params"].items():
        if name in kw_only and not star_done:
            parts.append("*")
            star_done = True
        token = name if "default" not in pspec else f"{name}={pspec['default']!r}"
        parts.append(token)
    return f"{verb}({', '.join(parts)})"


def _pb_spec_help(spec: dict, topic: str, coordinate_mode: str = "model", visual: bool = True) -> str:
    mode_note = (
        f"coordinate_mode={coordinate_mode}; visual={'on' if visual else 'off'} — "
        + ("coordinates are pixels of the last model screenshot." if coordinate_mode == "model"
           else "coordinates are CSS pixels.")
    )
    if topic == "ctx":
        return (
            "page.ctx: MutableMapping persisted to <flow_dir>/ctx.json in bootstrap finally.\n"
            "Limits: <=128 model-owned keys and <=16 KiB (16384 UTF-8 JSON bytes); values must be JSON-serializable without NaN.\n"
            "Keys cannot be deleted (del/pop/clear/popitem raise PermissionError). Reserved read-only keys: "
            "budget, frame_sha256, url, viewport, progress, handoff, recovery.\n"
            "Honest limit: normal exit, Checkpoint, caught/uncaught Python exceptions and sys.exit() persist ctx in finally; "
            "an outer timeout SIGKILL skips finally and loses this batch's unsaved ctx writes. Use page.checkpoint() or "
            "flush workspace files for crash-sensitive state. Never store secrets here for display; ctx is model-writable "
            "and never trusted by host completion/budget gates."
        )
    if topic == "state":
        return "page.state: read-only snapshot dict with keys {progress, url, viewport, budget, frame_sha256}."
    index = "\n".join(_pb_spec_signature(spec, v) for v in spec)
    header = (
        f"page API ({mode_note})\n"
        "Page verbs: " + ", ".join(spec) + "\n"
        "Attributes: page.state (snapshot), page.ctx (persisted mapping), page.Refused / page.Checkpoint / "
        "page.Deadline / page.ToolError.\n"
        "Escape hatches (not host-gated): cdp(), js(), inspect_compact(), locators, goto_url(), new_tab()."
    )
    if not topic:
        return header + "\n\nSignatures:\n" + index
    if topic in spec:
        entry = spec[topic]
        return f"{_pb_spec_signature(spec, topic)}\n{entry['doc']}\n({mode_note})"
    return f"Unknown help topic {topic!r}. See index below.\n\n{header}\n\nSignatures:\n{index}"


def pb_gate_request(gate_spec: str, op: str, args: dict, timeout: float = 5.0) -> dict:
    """One short loopback TCP JSON-line round trip. Transport/protocol failures raise PbRefused."""
    if not gate_spec:
        raise PbRefused("policy_gate_unavailable", "No policy gate configured for this batch")
    hostport, sep, token = str(gate_spec).rpartition(":")
    host, sep2, port_s = hostport.rpartition(":")
    if not (sep and sep2 and host == "127.0.0.1" and token and port_s.isdigit()):
        raise PbRefused("policy_gate_unavailable", "Malformed policy gate address")
    try:
        port = int(port_s)
    except (TypeError, ValueError):
        raise PbRefused("policy_gate_unavailable", "Malformed policy gate port") from None
    if not (1 <= port <= 65535):
        raise PbRefused("policy_gate_unavailable", "Policy gate port out of range")
    req = {"v": 1, "token": token, "op": op, "args": args}
    payload = (_json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
    if len(payload) > 65536:
        raise PbRefused("invalid_args", "Policy gate request exceeds 64 KiB limit")
    to = max(0.05, min(float(timeout), 5.0))
    try:
        with _socket.create_connection((host, port), timeout=to) as sock:
            sock.settimeout(to)
            sock.sendall(payload)
            chunks = []
            total = 0
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > 262145:
                    raise PbRefused("policy_gate_unavailable", "Policy gate response too large")
                if b"\n" in chunk:
                    break
    except PbRefused:
        raise
    except OSError:
        raise PbRefused("policy_gate_unavailable", "Policy gate is unavailable (fail-closed)") from None
    raw = b"".join(chunks).split(b"\n", 1)[0]
    try:
        obj = _json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PbRefused("policy_gate_unavailable", "Policy gate returned malformed JSON") from None
    if not isinstance(obj, dict) or "ok" not in obj:
        raise PbRefused("policy_gate_unavailable", "Policy gate returned invalid envelope")
    return obj
