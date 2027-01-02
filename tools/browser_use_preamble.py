"""Pure-stdlib ``page`` preamble + bootstrap renderer for visual ``browser_exec``.

Serialized classes/functions are real Python objects in this file and its
``browser_use_pb_*`` siblings, so they are syntax-checked, unit-testable in-process
and serializable via ``inspect.getsource`` into the harness subprocess (which has no
Hermes checkout on ``sys.path``).
"""

from __future__ import annotations

import inspect
import json
import os as _os
import time as _time
from typing import Any

import tools.browser_use_pb_actions as _m_actions
import tools.browser_use_pb_ctx as _m_ctx
import tools.browser_use_pb_frame as _m_frame
import tools.browser_use_pb_page as _m_page
import tools.browser_use_pb_util as _m_util
from tools.browser_use_contract import SPEC
from tools.browser_use_pb_ctx import PbCtx
from tools.browser_use_pb_frame import pb_capture_main_frame
from tools.browser_use_pb_page import PbPage
from tools.browser_use_pb_util import (
    GEOM_EXPR,
    PREAMBLE_STDLIB_IMPORTS,
    PbCheckpoint,
    PbDeadline,
    PbRefused,
    PbToolError,
    _pb_is_num,
    _pb_log,
    _pb_read_json,
    _pb_write_json_atomic,
    pb_gate_request,
)


class PbBatchRuntime:
    """Tracks one batch's dispatches, partial report persistence and main frame."""

    def __init__(self, cfg: dict, helpers: dict):
        self.cfg = cfg
        self.helpers = helpers or {}
        self.cdp = self.helpers.get("cdp")
        self.js = self.helpers.get("js")
        self.press_key = self.helpers.get("press_key")
        self.deadline = _time.monotonic() + float(cfg.get("deadline_s") or 60.0)
        self.outer_end_epoch = _time.time() + float(cfg.get("outer_remaining_s") or 120.0)
        self.coordinate_mode = cfg.get("coordinate_mode") or "css"
        self.upload_ledger = bool(cfg.get("upload_ledger"))
        self.gate_spec = cfg.get("gate")
        self.prev_frame_sha256 = (cfg.get("prev_frame") or {}).get("sha256")

        self.commands = 0
        self.actions: dict[str, int] = {}
        self.typed: list[str] = []
        self.temp_typed_count = 0
        self.waits = 0
        self.requests_made = 0
        self.dispatch_records: list[dict] = []
        self.readback_accepted: list[dict] = []
        self.early_readbacks = 0
        self.todo_request: str | None = None
        self.log_items: list = []
        self.log_truncation = False
        self.help_topics: list[str] = []
        self.refusals: list[dict] = []
        self.checkpoint = False
        self.deadline_hit = False
        self.sys_exit = None
        self.uncaught_refused = None
        self.error_code = None
        self.error = None
        self.error_trace = None
        self.needs_view_flag = False
        self.frame_captured = False
        self.frame_error = None
        self.frame_meta = None
        self.report_complete = False
        self.exit_code = 0
        self.skipped_uploads = 0
        self.skipped_already_dispatched = 0
        self.current_url_override = None
        self.measured_geometry = {}
        self.pin_applied = False
        self.guard_injected = False
        self.pre_batch_url = ""
        self.readback_values = {}
        self._geom_target_key = None

        ps = self.page_state()
        self.readback_values = dict(ps.get("readback") or {})
        reserved = {
            "budget": ps.get("budget"), "frame_sha256": ps.get("frame_sha256"),
            "url": ps.get("url"), "viewport": ps.get("viewport"), "progress": ps.get("progress"),
        }
        for hk in ("handoff", "recovery"):
            if cfg.get(hk) is not None:
                reserved[hk] = cfg[hk]
        raw_ctx = _pb_read_json(cfg.get("ctx_path", ""), {}) or {}
        model_keys = {k: v for k, v in raw_ctx.items()
                      if isinstance(k, str) and k not in PbCtx._reserved()}
        self.ctx_obj = PbCtx(model_keys, reserved)

    @property
    def report(self) -> dict:
        needs_view = bool(self.commands > 0 or self.checkpoint or self.needs_view_flag
                          or self.cfg.get("force_initial_frame"))
        return {
            "report_complete": self.report_complete,
            "commands": self.commands,
            "actions": dict(self.actions),
            "typed": list(self.typed),
            "temp_typed_count": self.temp_typed_count,
            "temporary_only": not self.typed,
            "temporary_input": bool(self.temp_typed_count) and not self.typed,
            "waits": self.waits,
            "requests_made": self.requests_made,
            "dispatch_records": list(self.dispatch_records),
            "dispatch_params": [{"op": r.get("op"), **r["params"]} for r in self.dispatch_records if isinstance(r.get("params"), dict)],
            "readback_accepted": list(self.readback_accepted),
            "early_readbacks": self.early_readbacks,
            "todo_request": self.todo_request,
            "log": list(self.log_items),
            "log_truncation": self.log_truncation,
            "help_printed": list(self.help_topics),
            "refusals": list(self.refusals),
            "checkpoint": self.checkpoint,
            "deadline": self.deadline_hit,
            "sys_exit": self.sys_exit,
            "uncaught_refused": self.uncaught_refused,
            "error_code": self.error_code,
            "error": self.error,
            "error_trace": self.error_trace,
            "needs_view": needs_view,
            "coordinate_mode": self.coordinate_mode,
            "guard_injected": self.guard_injected,
            "last_url": self.current_url_override or self.measured_geometry.get("url") or "",
            "frame": self.frame_meta,
            "frame_captured": self.frame_captured,
            "frame_error": self.frame_error,
            "skipped_uploads": self.skipped_uploads,
            "skipped_already_dispatched": self.skipped_already_dispatched,
            "pre_batch_url": self.pre_batch_url,
        }

    def page_state(self) -> dict:
        raw = _pb_read_json(self.cfg.get("page_state_path", ""), {}) or {}
        if not isinstance(raw, dict):
            raw = {}
        prog = dict(raw.get("progress") or {}) if isinstance(raw.get("progress"), dict) else {}
        return {
            "progress": prog,
            "url": str(raw.get("url") or ""),
            "viewport": dict(raw.get("viewport") or {}) if isinstance(raw.get("viewport"), dict) else {},
            "budget": dict(raw.get("budget") or {}) if isinstance(raw.get("budget"), dict) else {},
            "frame_sha256": raw.get("frame_sha256") or self.prev_frame_sha256,
            "readback": dict(raw.get("readback") or {}) if isinstance(raw.get("readback"), dict) else {},
        }

    def remaining_s(self) -> float:
        return max(0.05, self.deadline - _time.monotonic())

    def action_timeout(self) -> float:
        return min(30.0, self.remaining_s())

    def debug_log(self, msg: str) -> None:
        import logging as _lg
        _lg.getLogger("hermes.browser_use.pb").debug(msg)

    def check_deadline(self) -> None:
        if _time.monotonic() > self.deadline:
            raise PbDeadline("Batch internal deadline exceeded")

    def check_viewport_unchanged(self) -> None:
        prev = self.cfg.get("prev_frame") or {}
        css = prev.get("css_viewport")
        if not css or len(css) != 2:
            return
        self.ensure_target_pin()
        try:
            g = self.js(GEOM_EXPR) if callable(self.js) else None
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            raise PbRefused("viewport_changed", "Could not read viewport before coordinate action; inspect a fresh screenshot") from exc
        if not isinstance(g, dict) or not _pb_is_num(g.get("width")) or not _pb_is_num(g.get("height")):
            raise PbRefused("viewport_changed", "Viewport geometry unavailable; inspect a fresh screenshot before using coordinates")
        self.measured_geometry = {**g}
        if abs(g["width"] - css[0]) > 1.0 or abs(g["height"] - css[1]) > 1.0:
            raise PbRefused("viewport_changed", "Viewport changed; inspect a fresh screenshot before using coordinates")

    def check_guard_block(self) -> None:
        if not ((self.cfg.get("guard") or {}).get("script")) or not callable(self.js):
            return
        expr = "(() => { const b = window.__hermesBlockedAction || ''; if (b) window.__hermesBlockedAction = ''; return b; })()"
        try:
            val = self.js(expr)
        except (OSError, RuntimeError, ValueError, TypeError):
            return
        if isinstance(val, str) and val:
            raise PbRefused("host_policy_refused", "Host policy refused the page action")

    def gate_call_raw(self, op: str, args: dict, timeout: float | None = None) -> dict:
        return pb_gate_request(self.gate_spec, op, args, timeout or min(5.0, self.remaining_s()))

    def gate_checked(self, op: str, args: dict) -> dict:
        resp = self.gate_call_raw(op, args)
        if not isinstance(resp, dict) or resp.get("ok") is not True:
            raise PbRefused((resp or {}).get("code") or "policy_gate_unavailable",
                            (resp or {}).get("error") or "Policy gate refused the request")
        return resp

    def dispatch_action(self, op: str, fn, params_audit: dict | None = None, count_command: bool = False,
                        after_ok=None):
        self.check_deadline()
        self.check_guard_block()  # pre-existing escape-hatch guard marker -> refuse BEFORE record
        rec: dict[str, Any] = {"op": op, "ok": None}
        if params_audit is not None:
            rec["params"] = params_audit
        self.dispatch_records.append(rec)
        self.flush_partial()
        try:
            res = fn()
            rec["ok"] = True
            rec["effect"] = "none"
            if after_ok is not None:
                after_ok()
        except PbRefused as exc:
            # Explicit refusal (e.g. page guard preventDefault): no uncertain in-flight outcome.
            rec["ok"] = False
            rec["effect"] = "none"
            rec["error_code"] = exc.code
            self.flush_partial()
            raise
        except BaseException:
            # Non-refusal exception inside fn(): CDP side effect may be unconfirmed (ok stays None).
            self.flush_partial()
            raise
        if count_command:
            self.finish_command(op)
        self.flush_partial()
        return res

    def finish_command(self, op: str) -> None:
        self.commands += 1
        self.actions[op] = self.actions.get(op, 0) + 1

    def note_text(self, text: str, temporary: bool) -> None:
        if temporary:
            self.temp_typed_count += 1
        else:
            self.typed.append(text)

    def record_refusal(self, exc: PbRefused) -> None:
        self.refusals.append({"code": exc.code, "commands": self.commands})
        self.flush_partial()

    def mark_checkpoint(self) -> None:
        self.checkpoint = True
        self.needs_view_flag = True
        self.exit_code = 0

    def ensure_target_pin(self) -> None:
        if not self.cfg.get("pin_viewport"):
            return
        tk = self._pin_target_key()
        if tk and self._geom_target_key and tk != self._geom_target_key:
            self.ensure_geometry()

    def ensure_geometry(self) -> None:
        """Pin on first attach or target change only; never mask external viewport drift mid-task."""
        vp = self.cfg.get("viewport") or {}
        try:
            g = self.js(GEOM_EXPR) if callable(self.js) else None
            if isinstance(g, dict):
                self.measured_geometry = g
                if not self.pre_batch_url and g.get("url"):
                    self.pre_batch_url = str(g["url"])
        except (OSError, RuntimeError, ValueError, TypeError):
            _pb_log.debug("initial geometry read failed", exc_info=True)
        target_key = self._pin_target_key()
        self._geom_target_key = target_key
        if not (self.cfg.get("pin_viewport") and callable(self.cdp) and vp.get("width") and vp.get("height")):
            return
        w, h = int(vp["width"]), int(vp["height"])
        pin_path = _os.path.join(self.cfg["flow_dir"], "pin_state.json") if self.cfg.get("flow_dir") else ""
        prior_pin = _pb_read_json(pin_path, {}) if pin_path else {}
        already_on_target = isinstance(prior_pin, dict) and prior_pin.get("target_key") == target_key
        if already_on_target:
            cur_w = self.measured_geometry.get("width")
            cur_h = self.measured_geometry.get("height")
            self.pin_applied = bool(_pb_is_num(cur_w) and _pb_is_num(cur_h)
                                    and abs(cur_w - w) <= 1.0 and abs(cur_h - h) <= 1.0)
            return
        try:
            self.cdp("Emulation.setDeviceMetricsOverride", width=w, height=h,
                     deviceScaleFactor=float(self.cfg.get("device_scale_factor") or 1),
                     mobile=False, _response_timeout=5.0)
            self.pin_applied = True
            g2 = self.js(GEOM_EXPR) if callable(self.js) else None
            if isinstance(g2, dict):
                self.measured_geometry = g2
            if pin_path:
                _pb_write_json_atomic(pin_path, {"target_key": target_key, "width": w, "height": h})
        except (OSError, RuntimeError, ValueError, TypeError):
            self.pin_applied = False
            _pb_log.debug("viewport pin failed; using measured geometry", exc_info=True)

    def _pin_target_key(self) -> str:
        fn = self.helpers.get("current_tab")
        if callable(fn):
            try:
                tab = fn() or {}
                tid = tab.get("targetId") or tab.get("id")
                if tid:
                    return str(tid)
            except (OSError, RuntimeError, ValueError, TypeError):
                return "default"
        return "default"

    def inject_guard(self) -> None:
        script = (self.cfg.get("guard") or {}).get("script")
        if not script or not callable(self.cdp):
            return
        try:
            self.cdp("Page.addScriptToEvaluateOnNewDocument", source=script, runImmediately=True, _response_timeout=5.0)
            if callable(self.js):
                self.js(script)
            self.guard_injected = True
        except (OSError, RuntimeError, ValueError, TypeError):
            self.guard_injected = False
            _pb_log.debug("guard injection failed", exc_info=True)

    def capture_exception(self, exc: BaseException) -> None:
        if isinstance(exc, PbCheckpoint):
            self.mark_checkpoint()
            return
        if isinstance(exc, PbDeadline):
            self.deadline_hit = True
            self.exit_code = 124
            self.error_code = "deadline"
            self.error = str(exc) or "Batch internal deadline exceeded"
            return
        if isinstance(exc, SystemExit):
            code = exc.code
            if code is None or code == 0:
                self.sys_exit = 0
                self.exit_code = 0
            else:
                self.sys_exit = code
                self.exit_code = code if type(code) is int else 1
                self.error = f"SystemExit: {code}"
            return
        if isinstance(exc, PbRefused):
            self.uncaught_refused = exc.code
            self.exit_code = 1
            self.error_code = exc.code
            self.error = exc.message
            return
        self.exit_code = 1
        self.error_code = "tool_error" if isinstance(exc, PbToolError) else "program_error"
        self.error = f"{type(exc).__name__}: {exc}"[:600]
        self.error_trace = self._user_trace(exc)

    def _user_trace(self, exc: BaseException) -> str:
        import traceback as _tb
        code_path = self.cfg.get("code_path")
        frames = [f for f in _tb.extract_tb(exc.__traceback__) if f.filename == code_path]
        lines = [f"{_os.path.basename(f.filename)}:{f.lineno}: {f.line or ''}".strip() for f in frames[-3:]]
        return "\n".join(lines)[:1200]

    def flush_partial(self) -> None:
        path = self.cfg.get("batch_partial_json_path")
        if not path:
            return
        try:
            _pb_write_json_atomic(path, {**self.report, "report_complete": False})
        except OSError:
            _pb_log.debug("partial report flush failed", exc_info=True)

    def _check_residual_guard_block(self) -> None:
        if not ((self.cfg.get("guard") or {}).get("script")) or not callable(self.js):
            return
        if self.deadline_hit or self.uncaught_refused is not None:
            return
        expr = "(() => { const b = window.__hermesBlockedAction || ''; if (b) window.__hermesBlockedAction = ''; return b; })()"
        try:
            val = self.js(expr)
        except (OSError, RuntimeError, ValueError, TypeError):
            return
        if isinstance(val, str) and val:
            exc = PbRefused("host_policy_refused", "Host policy refused a page action")
            self.uncaught_refused = exc.code
            self.error_code = exc.code
            self.error = exc.message
            self.exit_code = 1
            self.record_refusal(exc)

    def _url_drifted_since_prev_frame(self) -> bool:
        prev = self.cfg.get("prev_frame") or {}
        prev_url = prev.get("url") or ""
        if not prev_url:
            return False
        try:
            u = self.js("location.href") if callable(self.js) else None
        except (OSError, RuntimeError, ValueError, TypeError):
            return True  # cannot confirm URL unchanged -> capture fresh frame rather than reuse blind
        if isinstance(u, str) and u:
            self.current_url_override = u
            return u != prev_url
        return False

    def finish_and_flush(self) -> None:
        self.report_complete = True
        try:
            _pb_write_json_atomic(self.cfg["ctx_path"], self.ctx_obj.model_items())
        except (OSError, KeyError, TypeError, ValueError):
            _pb_log.debug("ctx persist failed", exc_info=True)
        need_frame = bool(self.cfg.get("capture_frame", True)) and (
            self.commands > 0 or self.checkpoint or self.needs_view_flag
            or self.cfg.get("force_initial_frame") or self._url_drifted_since_prev_frame())
        if need_frame:
            self.ensure_target_pin()
            try:
                pb_capture_main_frame(self)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                self.frame_error = f"frame capture error: {type(exc).__name__}"
                _pb_log.debug("main frame capture failed", exc_info=True)
        if not self.frame_captured and callable(self.js):
            try:
                u = self.js("location.href")
                if isinstance(u, str) and u:
                    self.current_url_override = u
            except (OSError, RuntimeError, ValueError, TypeError):
                _pb_log.debug("final url read failed", exc_info=True)
        self._check_residual_guard_block()
        try:
            _pb_write_json_atomic(self.cfg["batch_json_path"], self.report)
        except OSError:
            _pb_log.debug("final batch report write failed", exc_info=True)


def _pb_init(cfg: dict, helpers: dict):
    rt = PbBatchRuntime(cfg, helpers)
    page = PbPage(rt, SPEC)
    rt.page = page
    rt.ensure_geometry()
    rt.inject_guard()
    return rt, page


def make_page_runtime(cfg: dict, helpers: dict | None = None):
    """In-process factory used by unit tests and mirrors the child bootstrap init."""
    return _pb_init(dict(cfg), dict(helpers or {}))


def _module_symbol_sources() -> list[str]:
    sources = []
    util_names = [
        "PbRefused", "PbToolError", "PbDeadline", "PbCheckpoint",
        "_pb_is_num", "_pb_write_json_atomic", "_pb_read_json", "_pb_bad",
        "_v_num", "_v_int", "_v_str", "_v_bool", "_v_opt_bool", "_v_opt_str", "_v_str_list",
        "_pb_check_readback_dict", "_v_readback", "_v_fields", "_v_any_json", "_pb_validate_value",
        "_cross_scroll", "_strict", "_pb_validate_args", "_pb_spec_signature", "_pb_spec_help",
        "pb_gate_request",
    ]
    for name in util_names:
        sources.append(inspect.getsource(getattr(_m_util, name)))
    sources.append(
        "_PB_TYPE_CHECKERS = {'num': _v_num, 'int': _v_int, 'str': _v_str, 'bool': _v_bool, "
        "'optional_bool': _v_opt_bool, 'optional_str': _v_opt_str, 'str_list': _v_str_list, "
        "'readback': _v_readback, 'fields': _v_fields, 'any_json': _v_any_json}\n"
        "_PB_CROSS_CHECKS = {'scroll': _cross_scroll}"
    )
    sources.append(f"GEOM_EXPR = {GEOM_EXPR!r}")
    for mod, names in (
        (_m_ctx, ["PbCtx"]),
        (_m_actions, ["PbActionsMixin"]),
        (_m_page, ["PbPage"]),
        (_m_frame, ["pb_capture_main_frame"]),
    ):
        for name in names:
            sources.append(inspect.getsource(getattr(mod, name)))
    sources.append(inspect.getsource(PbBatchRuntime))
    sources.append(inspect.getsource(_pb_init))
    return sources


_BOOTSTRAP_TEMPLATE = """\
# Bootstrap runs inside browser_harness.run's own globals() so harness helpers stay present.
_PB_CFG_JSON = {cfg_literal}
_PB_CFG = _json.loads(_PB_CFG_JSON)
_pb_rt, _pb_page = _pb_init(_PB_CFG, {{
    "cdp": globals().get("cdp"), "js": globals().get("js"),
    "press_key": globals().get("press_key"), "current_tab": globals().get("current_tab"),
}})
_hermes_ns = globals()
_hermes_ns["page"] = _pb_page
try:
    with open(_PB_CFG["code_path"], "r", encoding="utf-8") as _f:
        _src = _f.read()
    exec(compile(_src, _PB_CFG["code_path"], "exec"), _hermes_ns, _hermes_ns)
except BaseException as _exc:
    _pb_rt.capture_exception(_exc)
finally:
    _pb_rt.finish_and_flush()
_sys.exit(_pb_rt.exit_code)
"""


def render_preamble(cfg: dict) -> str:
    """Render full stdin suffix (PAGE_API_PREAMBLE + bootstrap) for one visual batch.

    Caller prepends ``_OWN_TAB_PREAMBLE``/``COMPACT_HELPERS_PREAMBLE`` when applicable.
    """
    spec_literal = json.dumps(json.dumps(SPEC, ensure_ascii=False), ensure_ascii=False)
    parts = [
        PREAMBLE_STDLIB_IMPORTS,
        f"SPEC = _json.loads({spec_literal})\n",
        "\n\n".join(_module_symbol_sources()),
        _BOOTSTRAP_TEMPLATE.format(cfg_literal=json.dumps(json.dumps(cfg, ensure_ascii=False))),
    ]
    return "\n".join(parts) + "\n"
