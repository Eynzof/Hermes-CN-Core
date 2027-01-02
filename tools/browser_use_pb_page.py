"""Non-action verbs and ``page`` assembly (serialized into child preamble)."""

from __future__ import annotations

import json as _json

from tools.browser_use_pb_actions import PbActionsMixin
from tools.browser_use_pb_ctx import PbCtx
from tools.browser_use_pb_util import (
    PbCheckpoint,
    PbDeadline,
    PbRefused,
    PbToolError,
    _pb_spec_help,
    _strict,
)


class PbPage(PbActionsMixin):
    """Injected ``page`` namespace: contract verbs, errors, read-only state and persisted ctx."""

    Refused = PbRefused
    Checkpoint = PbCheckpoint
    Deadline = PbDeadline
    ToolError = PbToolError

    def __init__(self, rt, spec: dict):
        self._rt = rt
        self._spec = spec
        self.ctx = rt.ctx_obj

    @property
    def state(self) -> dict:
        snap = self._rt.page_state()
        prog = dict(snap.get("progress") or {})
        if self._rt.todo_request is not None:
            prog["todo"] = self._rt.todo_request
        out = {
            "progress": prog, "url": snap.get("url") or "",
            "viewport": dict(snap.get("viewport") or {}),
            "budget": dict(snap.get("budget") or {}),
            "frame_sha256": snap.get("frame_sha256"),
        }
        return _json.loads(_json.dumps(out, default=str))

    @_strict
    def readback(self, values):
        rt = self._rt
        current = rt.page_state().get("readback") or {}
        if rt.commands > 0:
            rt.early_readbacks += 1
            return {"accepted": False, "reason": "readback_after_action", "readback": current}
        if not rt.prev_frame_sha256:
            return {"accepted": False, "reason": "no_prior_frame", "readback": current}
        rt.readback_accepted.append(dict(values))
        merged = {**current, **values}
        return {"accepted": True, "readback": merged}

    @_strict
    def log(self, value):
        rt = self._rt
        if len(rt.log_items) >= 10:
            rt.log_truncation = True
            return
        s = _json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(s) > 8000:
            rt.log_items.append(s[:8000])
            rt.log_truncation = True
        else:
            rt.log_items.append(_json.loads(s))
        return

    @_strict
    def checkpoint(self):
        self._rt.mark_checkpoint()
        raise PbCheckpoint("Checkpoint requested by program")

    @_strict
    def todo(self, text):
        self._rt.todo_request = text

    @_strict
    def budget(self):
        out = {"requests": self._rt.requests_made}
        snap = self._rt.cfg.get("page_budget")
        if isinstance(snap, dict):
            for k in ("requests_left", "reserved"):
                if k in snap:
                    out[k] = snap[k]
        return out

    @_strict
    def help(self, topic=""):
        self._rt.help_topics.append(topic or "index")
        visual = self._rt.cfg.get("runtime_visual", self._rt.coordinate_mode == "model")
        return _pb_spec_help(self._spec, topic, self._rt.coordinate_mode, visual)
