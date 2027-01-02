"""Per-batch loopback policy gate (host side): url_verdict, dialog_*, and upload_* hooks.

Only policy-sensitive verbs and host-owned dialog/upload ledgers cross this gate;
ordinary click/type dispatch stays in the child via harness CDP (Plan A).
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import secrets
import socketserver
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import urlsplit

from agent.memory_provider import spawn_context_thread
from agent.redact import redact_sensitive_text
from agent.runtime_scope import bind_profile_scope

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
_ALLOWED_OPS = ("url_verdict", "dialog_status", "dialog_respond", "upload_verdict", "upload_done")


def _redact(s: Any, limit: int = 2000) -> str:
    text = redact_sensitive_text(str(s or ""), force=True, redact_url_credentials=True)
    return text[:limit]


def _op_url_verdict(args: dict, ctx: SimpleNamespace) -> dict:
    url = args.get("url")
    if not isinstance(url, str) or not url or len(url) > 8192:
        return {"ok": False, "code": "invalid_args", "error": "url must be a non-empty string <=8192 chars"}
    scheme = (urlsplit(url).scheme or "").lower()
    if scheme not in ("http", "https"):
        return {"ok": False, "code": "unsupported_scheme", "error": "Only http/https URLs are allowed"}
    from tools.browser_url_policy import evaluate_url_safety, hybrid_routes_locally

    routes_local = hybrid_routes_locally(url)  # exactly once per URL (DNS rebinding floor)
    if routes_local and not ctx.local_sidecar:
        return {
            "ok": False,
            "code": "route_mismatch_private_url",
            "error": ("This private URL routes to the local sidecar, but this batch runs on another browser "
                      "endpoint. Send a separate browser_exec call with the literal URL in code so the whole "
                      "call routes to the local sidecar."),
        }
    err = evaluate_url_safety(url, auto_local=bool(routes_local))
    if err:
        return {"ok": False, "code": "url_policy_refused", "error": _redact(err.get("error") or "Blocked: unsafe URL")}
    return {"ok": True}


def _get_supervisor(task_id: Optional[str]):
    from tools.browser_use_flow import focused_supervisor_for_task
    return focused_supervisor_for_task(task_id)


def _op_dialog_status(args: dict, ctx: SimpleNamespace) -> dict:
    sup = _get_supervisor(ctx.task_id)
    if sup is None:
        return {"ok": True, "pending_dialogs": [], "supervisor_attached": False}
    snap = sup.snapshot()
    active = bool(getattr(snap, "active", True))
    out = []
    for d in getattr(snap, "pending_dialogs", ()) or ():
        item = d.to_dict() if hasattr(d, "to_dict") else dict(d)
        if not isinstance(item, dict):
            continue
        entry = {
            "id": str(item.get("id") or ""),
            "type": str(item.get("type") or ""),
            "message": _redact(item.get("message"), 2000),
        }
        if item.get("url"):
            entry["url"] = _redact(item.get("url"), 500)
        out.append(entry)
        if len(out) >= 32:
            break
    return {"ok": True, "pending_dialogs": out, "supervisor_attached": active}


def _op_dialog_respond(args: dict, ctx: SimpleNamespace) -> dict:
    accept = args.get("accept")
    if type(accept) is not bool:
        return {"ok": False, "code": "invalid_args", "error": "accept must be an explicit boolean"}
    prompt_text = args.get("prompt_text")
    dialog_id = args.get("dialog_id")
    if prompt_text is not None and (not isinstance(prompt_text, str) or len(prompt_text) > 4000):
        return {"ok": False, "code": "invalid_args", "error": "prompt_text must be a string <=4000 chars"}
    if dialog_id is not None and (not isinstance(dialog_id, str) or not dialog_id.strip()):
        return {"ok": False, "code": "invalid_args", "error": "dialog_id must be a non-empty string"}

    sup = _get_supervisor(ctx.task_id)
    if sup is None:
        return {"ok": False, "code": "no_supervisor",
                "error": "No CDP supervisor attached to this task; start a session with browser_exec first."}
    snap = sup.snapshot()
    if not getattr(snap, "active", True):
        return {"ok": False, "code": "no_supervisor", "error": "CDP supervisor is not active"}

    remaining = 10.0
    if callable(getattr(ctx, "remaining_timeout", None)):
        with contextlib.suppress(TypeError, ValueError):
            remaining = max(1.0, float(ctx.remaining_timeout()))
    action = "accept" if accept else "dismiss"
    res = sup.respond_to_dialog(action=action, prompt_text=prompt_text, dialog_id=dialog_id,
                                timeout=min(10.0, remaining))
    if isinstance(res, dict) and res.get("ok"):
        return {"ok": True, "action": action, "dialog": res.get("dialog") or {}}
    err = (res or {}).get("error") if isinstance(res, dict) else "Dialog response failed"
    return {"ok": False, "code": "dialog_error", "error": _redact(err, 1000)}


def _op_upload_verdict(args: dict, ctx: SimpleNamespace) -> dict:
    mgr = getattr(ctx, "upload_manager", None)
    if mgr is None:
        return {"ok": False, "code": "upload_ledger_disabled", "error": "Upload ledger is not enabled"}
    return mgr.verdict(args)


def _op_upload_done(args: dict, ctx: SimpleNamespace) -> dict:
    mgr = getattr(ctx, "upload_manager", None)
    if mgr is None:
        return {"ok": False, "code": "upload_ledger_disabled", "error": "Upload ledger is not enabled"}
    return mgr.done(args)


_DEFAULT_HANDLERS = {
    "url_verdict": _op_url_verdict,
    "dialog_status": _op_dialog_status,
    "dialog_respond": _op_dialog_respond,
    "upload_verdict": _op_upload_verdict,
    "upload_done": _op_upload_done,
}


class _GateTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False


class _GateHandler(socketserver.StreamRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5.0)

    def handle(self):
        server = self.server
        line = b""
        try:
            line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            obj = self._parse_line(line)
            if obj is None:
                self._send({"ok": False, "code": "invalid_gate_request"})
                return
            handler = server.gate_handlers[obj["op"]]
            with bind_profile_scope(server.gate_owning_home):
                resp = handler(obj["args"], server.gate_ctx)
            if not isinstance(resp, dict):
                resp = {"ok": False, "code": "gate_handler_error", "error": "Invalid gate handler result"}
            self._send(resp)
        except OSError:
            logger.debug("gate connection closed on timeout/io", exc_info=True)
        except Exception as exc:  # health: allow BLE001 -- gate worker boundary converts any failure to refusal
            logger.exception("gate handler failed: %s", exc)
            with contextlib.suppress(OSError):
                self._send({"ok": False, "code": "gate_handler_error", "error": _redact(exc, 400)})

    def _parse_line(self, line: bytes) -> Optional[dict]:
        if not line or len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
            return None
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(obj, dict) or obj.get("v") != 1:
            return None
        token = obj.get("token")
        if not isinstance(token, str):
            return None
        expected = self.server.gate_token.encode("utf-8")
        if not hmac.compare_digest(token.encode("utf-8"), expected):
            return None
        op = obj.get("op")
        if not isinstance(op, str) or op not in self.server.gate_handlers:
            return None
        args = obj.get("args", {})
        if not isinstance(args, dict):
            return None
        return {"op": op, "args": args}

    def _send(self, obj: dict) -> None:
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        if len(raw) > MAX_RESPONSE_BYTES:
            raw = b'{"ok": false, "code": "response_too_large"}\n'
        self.wfile.write(raw)
        self.wfile.flush()


class PolicyGate:
    """One loopback listener per visual batch; closed in host post-processing/timeout cleanup."""

    def __init__(self, task_id: str = "default", local_sidecar: bool = False,
                 flow_dir: Any = None, handlers: Optional[dict] = None, *,
                 owning_home: Optional[str] = None, upload_manager: Any = None,
                 remaining_timeout: Any = None, extra_ctx: Optional[dict] = None):
        self.task_id = task_id or "default"
        self.local_sidecar = bool(local_sidecar)
        self.flow_dir = flow_dir
        self._custom_handlers = handlers
        self._explicit_home = owning_home
        self.upload_manager = upload_manager
        self.remaining_timeout = remaining_timeout
        self.extra_ctx = dict(extra_ctx or {})
        self._server: Optional[_GateTCPServer] = None
        self._thread = None
        self.token = secrets.token_hex(16)
        self.spec: Optional[str] = None

    def start(self) -> str:
        from hermes_constants import get_hermes_home

        owning_home = self._explicit_home or str(get_hermes_home())
        handlers = dict(self._custom_handlers) if self._custom_handlers is not None else dict(_DEFAULT_HANDLERS)
        handlers = {k: v for k, v in handlers.items() if k in _ALLOWED_OPS}
        srv = _GateTCPServer(("127.0.0.1", 0), _GateHandler, bind_and_activate=True)
        srv.gate_token = self.token
        srv.gate_handlers = handlers
        srv.gate_owning_home = owning_home
        ctx_kw = {
            "task_id": self.task_id, "local_sidecar": self.local_sidecar,
            "flow_dir": self.flow_dir, "owning_home": owning_home,
            "upload_manager": self.upload_manager, "remaining_timeout": self.remaining_timeout,
        }
        ctx_kw.update(self.extra_ctx)
        srv.gate_ctx = SimpleNamespace(**ctx_kw)
        self._server = srv
        port = srv.server_address[1]
        self.spec = f"127.0.0.1:{port}:{self.token}"
        self._thread = spawn_context_thread(self._serve, name=f"bu-policy-gate-{port}", daemon=True)
        self._thread.start()
        return self.spec

    def _serve(self) -> None:
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.serve_forever(poll_interval=0.05)

    def close(self) -> None:
        srv = self._server
        self._server = None
        if srv is None:
            return
        with contextlib.suppress(Exception):
            srv.shutdown()
        with contextlib.suppress(OSError):
            srv.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
