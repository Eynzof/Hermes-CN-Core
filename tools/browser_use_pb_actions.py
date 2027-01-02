"""Coordinate and page-action verbs for ``page`` (serialized into child preamble)."""

from __future__ import annotations

import sys as _sys
import time as _time
from urllib.parse import urlsplit as _urlsplit

from tools.browser_use_pb_util import PbCheckpoint, PbRefused, PbToolError, _strict


class PbActionsMixin:
    """Action verbs; expects self._rt (runtime) and self._verb wrapper."""

    def _point_css(self, x, y) -> tuple[float, float]:
        rt = self._rt
        prev = rt.cfg.get("prev_frame") or {}
        if rt.coordinate_mode == "model":
            ms = prev.get("model_size") or []
            orig = prev.get("orig_size") or []
            css = prev.get("css_viewport") or []
            if len(ms) != 2 or len(orig) != 2 or len(css) != 2:
                raise PbRefused("invalid_args", "No previous model frame geometry for coordinate_mode=model")
            bw, bh = ms
            limit_x, limit_y = bw * 2, bh * 2
            if not (0 <= x <= limit_x and 0 <= y <= limit_y):
                raise PbRefused("invalid_args", "Coordinate outside allowed model-image bounds")
            ow, oh = orig
            cw, ch = css
            return x * (ow / ms[0]) * (cw / ow), y * (oh / ms[1]) * (ch / oh)
        css = prev.get("css_viewport") or []
        if len(css) == 2:
            bw, bh = css
        else:
            vp = rt.cfg.get("viewport") or {}
            bw, bh = vp.get("width") or 10000, vp.get("height") or 10000
        if not (0 <= x <= bw * 2 and 0 <= y <= bh * 2):
            raise PbRefused("invalid_args", "Coordinate outside allowed viewport bounds")
        return float(x), float(y)

    def _pre_coord(self, *coords):
        self._rt.check_deadline()
        pts = []
        for i in range(0, len(coords), 2):
            pts.append(self._point_css(coords[i], coords[i + 1]))
        self._rt.check_viewport_unchanged()
        return pts

    def _mouse_click(self, x_css: float, y_css: float, button: str, count: int):
        to = self._rt.action_timeout()
        self._rt.cdp("Input.dispatchMouseEvent", type="mousePressed", x=x_css, y=y_css,
                     button=button, clickCount=count, _response_timeout=to)
        self._rt.cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x_css, y=y_css,
                     button=button, clickCount=count, _response_timeout=to)

    def _select_all_keys(self) -> int:
        return 4 if _sys.platform == "darwin" else 2

    def _type_raw(self, text: str):
        self._rt.cdp("Input.insertText", text=text, _response_timeout=self._rt.action_timeout())

    def _select_all(self):
        self._rt.press_key("a", modifiers=self._select_all_keys())

    def _parse_combo(self, key: str):
        if key == "+":
            return "+", []
        if key.endswith("++"):
            prefix = key[:-2]
            return "+", [m for m in prefix.split("+") if m]
        parts = [p for p in key.split("+") if p]
        if not parts:
            return "+", []
        return parts[-1], parts[:-1]

    def _press_normalized(self, key: str):
        base, mods = self._parse_combo(key)
        if base.lower() == "plus":
            base = "+"
        mask = 0
        ctrl_bit = self._select_all_keys()
        mod_table = {
            "alt": 1, "meta": 4, "cmd": 4, "command": 4, "super": 4, "shift": 8,
            "control": ctrl_bit, "ctrl": ctrl_bit, "controlormeta": ctrl_bit,
        }
        for m in mods:
            ml = m.lower()
            if ml not in mod_table:
                raise PbRefused("invalid_args", f"Unknown modifier {m!r} in key combo")
            mask |= mod_table[ml]
        self._rt.press_key(base, modifiers=mask)
        return base, mask

    @_strict
    def click(self, x, y, button="left", count=1):
        (x_css, y_css), = self._pre_coord(x, y)

        def run():
            self._mouse_click(x_css, y_css, button, count)
            return True

        self._rt.dispatch_action("click", run, {"x_css": x_css, "y_css": y_css, "button": button, "count": count},
                                 count_command=False)
        self._rt.check_guard_block()
        self._rt.finish_command("click")

    @_strict
    def type_text(self, text, clear=False, *, temporary=False):
        self._rt.check_deadline()

        def run():
            if clear:
                self._select_all()
            if text:
                self._type_raw(text)
            elif clear:
                self._rt.press_key("BackSpace", modifiers=0)
            return True

        self._rt.dispatch_action("type_text", run, {"chars": len(text), "clear": bool(clear)}, count_command=False)
        self._rt.check_guard_block()
        self._rt.note_text(text, temporary)
        self._rt.finish_command("type_text")

    @_strict
    def clear_and_type(self, x, y, text, *, temporary=False):
        (x_css, y_css), = self._pre_coord(x, y)

        def run():
            self._mouse_click(x_css, y_css, "left", 1)
            self._select_all()
            if text:
                self._type_raw(text)
            else:
                self._rt.press_key("BackSpace", modifiers=0)
            return True

        self._rt.dispatch_action("clear_and_type", run, {"x_css": x_css, "y_css": y_css, "chars": len(text)},
                                 count_command=False)
        self._rt.check_guard_block()
        self._rt.note_text(text, temporary)
        self._rt.finish_command("clear_and_type")

    @_strict
    def fill_texts(self, fields, *, clear=False, temporary=False):
        results = []
        for idx, (x, y, text) in enumerate(fields):
            (x_css, y_css), = self._pre_coord(x, y)

            def run(x_css=x_css, y_css=y_css, text=text):
                self._mouse_click(x_css, y_css, "left", 1)
                if clear:
                    self._select_all()
                if text:
                    self._type_raw(text)
                elif clear:
                    self._rt.press_key("BackSpace", modifiers=0)
                return True

            self._rt.dispatch_action("fill_texts", run,
                                     {"index": idx, "x_css": x_css, "y_css": y_css, "chars": len(text)},
                                     count_command=False)
            self._rt.check_guard_block()
            self._rt.note_text(text, temporary)
            self._rt.finish_command("fill_texts")
            results.append(idx)

    @_strict
    def press(self, key):
        self._rt.check_deadline()
        norm = self._press_display(key)

        def run():
            self._press_normalized(key)
            return True

        self._rt.dispatch_action("press", run, {"key": norm}, count_command=False)
        self._rt.finish_command("press")

    def _press_display(self, key: str) -> str:
        base, mods = self._parse_combo(key)
        if base.lower() == "plus":
            base = "+"
        names = {"Control": "ControlOrMeta", "Ctrl": "ControlOrMeta"}
        norm_mods = [names.get(m, m) for m in mods]
        return "+".join([*norm_mods, base])

    @_strict
    def scroll(self, x, y, dy=0, dx=0):
        (x_css, y_css), = self._pre_coord(x, y)

        def run():
            self._rt.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x_css, y=y_css,
                         deltaX=dx, deltaY=dy, _response_timeout=self._rt.action_timeout())
            return True

        self._rt.dispatch_action("scroll", run, {"x_css": x_css, "y_css": y_css, "dx": dx, "dy": dy},
                                 count_command=False)
        self._rt.finish_command("scroll")
        self._rt.mark_checkpoint()
        raise PbCheckpoint("Scroll completed; observe fresh viewport before next coordinates")

    @_strict
    def drag(self, x, y, to_x, to_y):
        (x_css, y_css), (tx_css, ty_css) = self._pre_coord(x, y, to_x, to_y)

        def run():
            cdp = self._rt.cdp
            to = self._rt.action_timeout()
            cdp("Input.dispatchMouseEvent", type="mousePressed", x=x_css, y=y_css, button="left", clickCount=1,
                _response_timeout=to)
            for step in range(1, 13):
                f = step / 12.0
                self._rt.check_deadline()
                cdp("Input.dispatchMouseEvent", type="mouseMoved",
                    x=x_css + (tx_css - x_css) * f, y=y_css + (ty_css - y_css) * f,
                    button="left", buttons=1, _response_timeout=to)
            cdp("Input.dispatchMouseEvent", type="mouseReleased", x=tx_css, y=ty_css, button="left", clickCount=1,
                _response_timeout=to)
            return True

        self._rt.dispatch_action("drag", run, {"x_css": x_css, "y_css": y_css, "to_x": tx_css, "to_y": ty_css},
                                 count_command=False)
        self._rt.finish_command("drag")

    @_strict
    def wait(self, seconds):
        end = _time.monotonic() + float(seconds)
        while True:
            self._rt.check_deadline()
            now = _time.monotonic()
            if now >= end:
                break
            _time.sleep(min(0.25, end - now, max(0.01, self._rt.remaining_s())))
        self._rt.waits += 1

    @_strict
    def navigate(self, url):
        scheme = _urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            raise PbRefused("unsupported_scheme", "page.navigate supports only http and https URLs")
        self._rt.check_deadline()
        resp = self._rt.gate_checked("url_verdict", {"url": url})
        if resp.get("ok") is not True:
            raise PbRefused(resp.get("code") or "url_policy_refused", resp.get("error") or "URL refused by policy")

        def run():
            self._rt.cdp("Page.navigate", url=url, _response_timeout=max(5.0, self._rt.action_timeout()))
            return True

        self._rt.dispatch_action("navigate", run, {"url": url}, count_command=False)
        self._rt.finish_command("navigate")
        self._rt.current_url_override = url
        self._rt.mark_checkpoint()
        raise PbCheckpoint("Navigation started; batch ended for fresh observation")

    @_strict
    def dialog(self, action="status", *, accept=None, prompt_text=None, dialog_id=None):
        if prompt_text is not None and (not isinstance(prompt_text, str) or len(prompt_text) > 4000):
            raise PbRefused("invalid_args", "prompt_text must be a string <=4000 chars")
        if dialog_id is not None and (not isinstance(dialog_id, str) or not dialog_id.strip()):
            raise PbRefused("invalid_args", "dialog_id must be a non-empty string or None")
        if action == "status":
            if accept is not None or prompt_text is not None:
                raise PbRefused("invalid_args", "action='status' takes no accept/prompt_text")
            resp = self._rt.gate_checked("dialog_status", {})
            return {k: resp[k] for k in ("pending_dialogs", "supervisor_attached") if k in resp}
        resolved = self._resolve_dialog_accept(action, accept)
        if not resolved and prompt_text is not None:
            raise PbRefused("invalid_args", "prompt_text is only valid when accepting a prompt dialog")
        resp = self._rt.gate_checked("dialog_respond", {
            "accept": resolved, "prompt_text": prompt_text, "dialog_id": dialog_id,
        })
        if resp.get("ok") is not True:
            raise PbRefused(resp.get("code") or "dialog_error", resp.get("error") or "Dialog response failed")
        self._rt.record_confirmed_gate_action("dialog")
        self._rt.needs_view_flag = True
        return {"action": "accept" if resolved else "dismiss", "dialog": resp.get("dialog") or {}}

    def _resolve_dialog_accept(self, action, accept):
        if action == "accept":
            if accept is False:
                raise PbRefused("invalid_args", "action='accept' conflicts with accept=False")
            return True
        if action == "dismiss":
            if accept is True:
                raise PbRefused("invalid_args", "action='dismiss' conflicts with accept=True")
            return False
        if action == "respond":
            if type(accept) is not bool:
                raise PbRefused("invalid_args", "action='respond' requires explicit boolean accept")
            return accept
        raise PbRefused("invalid_args", "dialog action must be status, accept, dismiss or respond")

    @_strict
    def upload(self, x, y, files, work_id, *, mode="input"):
        (x_css, y_css), = self._pre_coord(x, y)
        rt = self._rt
        target_id = self._target_id()
        if rt.upload_ledger:
            verdict = rt.gate_checked("upload_verdict", {
                "work_id": work_id, "files": list(files), "mode": mode,
                "x_css": round(x_css, 2), "y_css": round(y_css, 2), "target_id": target_id,
            })
            if verdict.get("already_dispatched") or not verdict.get("files_to_upload"):
                rt.skipped_uploads += 1
                return {"uploaded": [], "already_dispatched": True, "files_to_upload": []}
            to_upload = list(verdict["files_to_upload"])
            upload_id = verdict.get("upload_id")
        else:
            if mode not in ("input", "drop"):
                raise PbRefused("invalid_args", "upload mode must be input or drop")
            to_upload, upload_id = list(files), None

        def run():
            node = rt.cdp("DOM.getNodeForLocation", x=round(x_css), y=round(y_css),
                          _response_timeout=rt.action_timeout())
            bid = node.get("backendNodeId")
            params = {"files": to_upload, "_response_timeout": rt.action_timeout()}
            if bid is not None:
                params["backendNodeId"] = bid
            elif node.get("nodeId") is not None:
                params["nodeId"] = node["nodeId"]
            else:
                raise PbToolError("No DOM node at upload coordinates")
            rt.cdp("DOM.setFileInputFiles", **params)
            multiple = self._probe_multiple(bid)
            if upload_id is not None:
                rt.gate_checked("upload_done", {"upload_id": upload_id, "ok": True, "multiple": multiple})
            return multiple

        self.run_upload_dispatch(run, to_upload, upload_id)
        self._rt.finish_command("upload")
        self._rt.needs_view_flag = True
        return {"uploaded": len(to_upload), "work_id": work_id}

    def run_upload_dispatch(self, run, files, upload_id):
        try:
            self._rt.dispatch_action("upload", run, {"files_count": len(files)}, count_command=False)
        except Exception:  # health: allow BLE001 -- notify host of failed upload then re-raise original error
            if upload_id is not None:
                try:
                    self._rt.gate_call_raw("upload_done", {"upload_id": upload_id, "ok": False})
                except (OSError, RuntimeError, ValueError):
                    self._rt.debug_log("upload_done(false) notify failed")
            raise

    def _probe_multiple(self, bid):
        if bid is None:
            return None
        try:
            desc = self._rt.cdp("DOM.describeNode", backendNodeId=bid, _response_timeout=3.0)
            attrs = (desc.get("node") or {}).get("attributes") or []
            return "multiple" in attrs
        except (OSError, RuntimeError, ValueError):
            return None

    def _target_id(self):
        fn = self._rt.helpers.get("current_tab")
        if callable(fn):
            try:
                tab = fn() or {}
                return str(tab.get("targetId") or tab.get("id") or "")
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                return ""
        return ""
