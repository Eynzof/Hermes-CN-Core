"""Coordinate and page-action verbs for ``page`` (serialized into child preamble)."""

from __future__ import annotations

import sys as _sys
import time as _time
from urllib.parse import urlsplit as _urlsplit

from tools.browser_use_pb_util import PbCheckpoint, PbRefused, PbToolError, _strict


class PbActionsMixin:
    """Action verbs; expects self._rt (runtime) and self._verb wrapper."""

    _NAMED_KEYS = {
        "enter": "Enter", "tab": "Tab", "backspace": "Backspace", "escape": "Escape", "esc": "Escape",
        "delete": "Delete", "del": "Delete", "arrowleft": "ArrowLeft", "left": "ArrowLeft",
        "arrowup": "ArrowUp", "up": "ArrowUp", "arrowright": "ArrowRight", "right": "ArrowRight",
        "arrowdown": "ArrowDown", "down": "ArrowDown", "home": "Home", "end": "End",
        "pageup": "PageUp", "pagedown": "PageDown", "space": " ",
    }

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
            if not (0 <= x <= bw * 2 and 0 <= y <= bh * 2):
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

    _VK_MAP = {
        "Backspace": (8, "Backspace"), "Enter": (13, "Enter"), "Tab": (9, "Tab"), "Escape": (27, "Escape"),
        "Delete": (46, "Delete"), " ": (32, "Space"), "ArrowLeft": (37, "ArrowLeft"), "ArrowUp": (38, "ArrowUp"),
        "ArrowRight": (39, "ArrowRight"), "ArrowDown": (40, "ArrowDown"), "Home": (36, "Home"), "End": (35, "End"),
        "PageUp": (33, "PageUp"), "PageDown": (34, "PageDown"),
    }

    def _press_shortcut_cdp(self, key: str, modifiers: int) -> None:
        """Send a keyboard shortcut via rawKeyDown/keyUp WITHOUT text so Ctrl+A never types 'a'."""
        if key in self._VK_MAP:
            vk, code = self._VK_MAP[key]
            key_val = key
        else:
            ch = key if len(key) == 1 else key[:1]
            if ch.isascii() and ch.isalpha():
                vk, code, key_val = ord(ch.upper()), f"Key{ch.upper()}", ch
            elif ch == "+":
                vk, code, key_val = 187, "Equal", "+"
                modifiers |= 8
            else:
                vk, code, key_val = ord(ch.upper()), "", ch
        to = self._rt.action_timeout()
        params = {"key": key_val, "code": code, "windowsVirtualKeyCode": vk,
                  "nativeVirtualKeyCode": vk, "modifiers": modifiers}
        self._rt.cdp("Input.dispatchKeyEvent", type="rawKeyDown", **params, _response_timeout=to)
        self._rt.cdp("Input.dispatchKeyEvent", type="keyUp", **params, _response_timeout=to)

    def _select_all(self):
        self._press_shortcut_cdp("a", self._select_all_keys())

    def _backspace(self):
        self._rt.press_key("Backspace", modifiers=0)

    def _type_or_clear_text(self, text: str, clear: bool) -> None:
        if clear:
            self._select_all()
        if text:
            self._type_raw(text)
        elif clear:
            self._backspace()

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

    def _normalize_press(self, key: str) -> tuple[str, int]:
        """Validate combo/key whitelist and return (harness key, modifier mask) BEFORE dispatch."""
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
        if len(base) == 1:
            if ord(base) < 32:
                raise PbRefused("invalid_args", "Control character is not a pressable key")
        elif base.lower() in self._NAMED_KEYS:
            base = self._NAMED_KEYS[base.lower()]
        else:
            raise PbRefused("invalid_args", f"Unsupported key name {base!r}")
        return base, mask

    def _press_display(self, key: str) -> str:
        base, mods = self._parse_combo(key)
        if base.lower() == "plus":
            base = "+"
        names = {"Control": "ControlOrMeta", "Ctrl": "ControlOrMeta"}
        norm_mods = [names.get(m, m) for m in mods]
        return "+".join([*norm_mods, base])

    def _clear_type_run(self, x_css, y_css, text, clear):
        def run():
            self._mouse_click(x_css, y_css, "left", 1)
            # Post-click guard check BEFORE Ctrl+A / insertText so a blocked click never
            # types replacement text into a previously focused unprotected field.
            self._rt.check_guard_block()
            self._type_or_clear_text(text, clear)
            return True

        return run

    @_strict
    def click(self, x, y, button="left", count=1):
        (x_css, y_css), = self._pre_coord(x, y)

        def run():
            self._mouse_click(x_css, y_css, button, count)
            return True

        self._rt.dispatch_action(
            "click", run, {"x_css": x_css, "y_css": y_css, "button": button, "count": count},
            count_command=True, after_ok=self._rt.check_guard_block)

    @_strict
    def type_text(self, text, clear=False, *, temporary=False):
        self._rt.check_deadline()

        def run():
            self._type_or_clear_text(text, clear)
            return True

        def after():
            self._rt.check_guard_block()
            self._rt.note_text(text, temporary)

        self._rt.dispatch_action("type_text", run, {"chars": len(text), "clear": bool(clear)},
                                 count_command=True, after_ok=after)

    @_strict
    def clear_and_type(self, x, y, text, *, temporary=False):
        (x_css, y_css), = self._pre_coord(x, y)

        def after():
            self._rt.check_guard_block()
            self._rt.note_text(text, temporary)

        self._rt.dispatch_action(
            "clear_and_type", self._clear_type_run(x_css, y_css, text, True),
            {"x_css": x_css, "y_css": y_css, "chars": len(text)}, count_command=True, after_ok=after)

    @_strict
    def fill_texts(self, fields, *, clear=False, temporary=False):
        # Validate ALL coordinates/bounds and initial viewport before typing any field (§4.3).
        flat = [c for item in fields for c in (item[0], item[1])]
        pts = self._pre_coord(*flat)
        results = []
        for idx, ((x, y, text), (x_css, y_css)) in enumerate(zip(fields, pts)):
            self._rt.check_deadline()
            if idx > 0:
                self._rt.check_viewport_unchanged()

            def after(t=text):
                self._rt.check_guard_block()
                self._rt.note_text(t, temporary)

            self._rt.dispatch_action(
                "fill_texts", self._clear_type_run(x_css, y_css, text, clear),
                {"index": idx, "x_css": x_css, "y_css": y_css, "chars": len(text)},
                count_command=True, after_ok=after)
            results.append(idx)
        return results

    @_strict
    def press(self, key):
        base, mask = self._normalize_press(key)

        def run():
            if mask & (1 | 2 | 4):
                self._press_shortcut_cdp(base, mask)
            else:
                self._rt.press_key(base, modifiers=mask)
            return True

        self._rt.dispatch_action("press", run, {"key": self._press_display(key)},
                                 count_command=True, after_ok=self._rt.check_guard_block)

    @_strict
    def scroll(self, x, y, dy=0, dx=0):
        (x_css, y_css), = self._pre_coord(x, y)

        def run():
            self._rt.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x_css, y=y_css,
                         deltaX=dx, deltaY=dy, _response_timeout=self._rt.action_timeout())
            return True

        self._rt.dispatch_action("scroll", run, {"x_css": x_css, "y_css": y_css, "dx": dx, "dy": dy},
                                 count_command=True, after_ok=self._rt.check_guard_block)
        self._rt.mark_checkpoint()
        raise PbCheckpoint("Scroll completed; observe fresh viewport before next coordinates")

    def _release_after_drift(self, x, y, to):
        try:
            self._rt.cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y,
                         button="left", clickCount=1, _response_timeout=to)
        except (RuntimeError, OSError):
            self._rt.debug_log("mouse release after drag drift failed")

    @_strict
    def drag(self, x, y, to_x, to_y):
        (x_css, y_css), (tx_css, ty_css) = self._pre_coord(x, y, to_x, to_y)

        def run():
            cdp = self._rt.cdp
            to = self._rt.action_timeout()
            cdp("Input.dispatchMouseEvent", type="mousePressed", x=x_css, y=y_css, button="left", clickCount=1,
                _response_timeout=to)
            for step in range(1, 13):
                self._rt.check_deadline()
                f = step / 12.0
                mx, my = x_css + (tx_css - x_css) * f, y_css + (ty_css - y_css) * f
                try:
                    self._rt.check_viewport_unchanged()
                except PbRefused as exc:
                    self._release_after_drift(mx, my, to)
                    raise PbToolError("Viewport changed during drag; drag aborted", effect="unknown") from exc
                cdp("Input.dispatchMouseEvent", type="mouseMoved", x=mx, y=my,
                    button="left", buttons=1, _response_timeout=to)
            cdp("Input.dispatchMouseEvent", type="mouseReleased", x=tx_css, y=ty_css, button="left", clickCount=1,
                _response_timeout=to)
            return True

        self._rt.dispatch_action("drag", run, {"x_css": x_css, "y_css": y_css, "to_x": tx_css, "to_y": ty_css},
                                 count_command=True)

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
        self._rt.gate_checked("url_verdict", {"url": url})

        def run():
            self._rt.cdp("Page.navigate", url=url, _response_timeout=max(5.0, self._rt.action_timeout()))
            return True

        self._rt.dispatch_action("navigate", run, {"url": url}, count_command=True)
        self._rt.mark_checkpoint()
        raise PbCheckpoint("Navigation started; batch ended for fresh observation")

    @_strict
    def dialog(self, action="status", *, accept=None, prompt_text=None, dialog_id=None):
        if prompt_text is not None and (not isinstance(prompt_text, str) or len(prompt_text) > 4000):
            raise PbRefused("invalid_args", "prompt_text must be a string <=4000 chars")
        if dialog_id is not None and (not isinstance(dialog_id, str) or not dialog_id.strip()):
            raise PbRefused("invalid_args", "dialog_id must be a non-empty string or None")
        self._rt.needs_view_flag = True
        if action == "status" and accept is None:
            if prompt_text is not None:
                raise PbRefused("invalid_args", "action='status' takes no prompt_text")
            resp = self._rt.gate_checked("dialog_status", {})
            return {k: resp[k] for k in ("pending_dialogs", "supervisor_attached") if k in resp}
        resolved = self._resolve_dialog_accept(action, accept)
        if not resolved and prompt_text is not None:
            raise PbRefused("invalid_args", "prompt_text is only valid when accepting a prompt dialog")

        def run():
            return self._rt.gate_checked("dialog_respond", {
                "accept": resolved, "prompt_text": prompt_text, "dialog_id": dialog_id,
            })

        resp = self._rt.dispatch_action("dialog", run, {"accept": resolved}, count_command=True)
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
        if action in ("respond", "status"):
            if type(accept) is not bool:
                raise PbRefused("invalid_args", f"action={action!r} with dialog action requires boolean accept")
            return accept
        raise PbRefused("invalid_args", "dialog action must be status, accept, dismiss or respond (or accept=True/False)")

    def _resolve_file_input(self, x_css, y_css):
        expr = (
            "(() => { const isF = n => n && n.tagName === 'INPUT' && n.type === 'file'; "
            f"const el = document.elementFromPoint({float(x_css)!r}, {float(y_css)!r}); "
            "if (!el) return null; if (isF(el)) return el; "
            "const l = el.closest && el.closest('label'); if (l && isF(l.control)) return l.control; "
            "if (isF(el.control)) return el.control; "
            "if (el.tagName !== 'BODY' && el.tagName !== 'HTML' && el.querySelector) "
            "return el.querySelector(':scope > input[type=file]'); return null; })()"
        )
        ev = self._rt.cdp("Runtime.evaluate", expression=expr, returnByValue=False,
                          _response_timeout=self._rt.action_timeout())
        res = (ev or {}).get("result") or {}
        oid = res.get("objectId") if res.get("subtype") == "node" else None
        if not oid:
            raise PbRefused("invalid_args", "No file input element at upload coordinates")
        return oid, self._read_multiple_prop(oid)

    def _read_multiple_prop(self, oid):
        try:
            r = self._rt.cdp(
                "Runtime.callFunctionOn", objectId=oid,
                functionDeclaration="function() { return this.tagName === 'INPUT' && this.type === 'file' ? !!this.multiple : null; }",
                returnByValue=True, _response_timeout=min(5.0, self._rt.action_timeout()))
            val = ((r or {}).get("result") or {}).get("value")
            return val if type(val) is bool else None
        except (OSError, RuntimeError, ValueError, TypeError):
            return None

    def _notify_upload_done(self, upload_id, ok, multiple=None):
        if upload_id is None:
            return
        try:
            self._rt.gate_call_raw("upload_done", {"upload_id": upload_id, "ok": ok, "multiple": multiple},
                                   timeout=min(5.0, self._rt.remaining_s()))
        except PbRefused:
            self._rt.debug_log("upload_done gate notify refused/unavailable")

    @_strict
    def upload(self, x, y, files, work_id, *, mode="input"):
        if mode != "input":
            raise PbRefused("unsupported_upload_mode", "Only mode='input' is supported in P3")
        (x_css, y_css), = self._pre_coord(x, y)
        rt = self._rt
        rt.check_guard_block()  # refuse pre-existing guard block BEFORE ledger in_flight write
        oid, multiple = self._resolve_file_input(x_css, y_css)
        if rt.upload_ledger:
            verdict = rt.gate_checked("upload_verdict", {
                "work_id": work_id, "files": list(files), "mode": mode,
                "x_css": round(x_css, 2), "y_css": round(y_css, 2), "target_id": self._target_id(),
            })
            if verdict.get("already_dispatched") or not verdict.get("files_to_upload"):
                rt.skipped_uploads += 1
                rt.skipped_already_dispatched += 1
                rt.flush_partial()
                return {"uploaded": 0, "already_dispatched": True, "files_to_upload": [],
                        "note": "skipped_already_dispatched"}
            to_upload = list(verdict["files_to_upload"])
            upload_id = verdict.get("upload_id")
        else:
            to_upload, upload_id = list(files), None

        def run():
            rt.cdp("DOM.setFileInputFiles", files=to_upload, objectId=oid, _response_timeout=rt.action_timeout())
            return True

        try:
            self._rt.dispatch_action("upload", run, {"files_count": len(to_upload)}, count_command=True)
        except Exception:  # health: allow BLE001 -- report unconfirmed upload outcome to host ledger then re-raise
            self._notify_upload_done(upload_id, False)
            raise
        self._notify_upload_done(upload_id, True, multiple if len(to_upload) > 1 else None)
        self._rt.needs_view_flag = True
        return {"uploaded": len(to_upload), "work_id": work_id}

    def _target_id(self):
        fn = self._rt.helpers.get("current_tab")
        if callable(fn):
            try:
                tab = fn() or {}
                return str(tab.get("targetId") or tab.get("id") or "")
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                return ""
        return ""
