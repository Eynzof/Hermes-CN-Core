"""Loopback policy gate: protocol/auth, profile scope, url_verdict and dialog ops."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.runtime_scope import bind_profile_scope
from hermes_constants import get_hermes_home
from tools.browser_use_gate import PolicyGate
from tools.browser_use_pb_util import PbRefused, pb_gate_request


def _raw_line(spec: str, payload, raw_bytes: bytes | None = None) -> dict:
    # spec = 127.0.0.1:port:token
    hostport = spec.rsplit(":", 1)[0]
    host, port_s = hostport.split(":")
    with socket.create_connection((host, int(port_s)), timeout=3.0) as sock:
        sock.settimeout(3.0)
        data = raw_bytes if raw_bytes is not None else (json.dumps(payload).encode("utf-8") + b"\n")
        sock.sendall(data)
        buf = b""
        while not buf.endswith(b"\n") and len(buf) < 512 * 1024:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode("utf-8")) if buf else {}


def test_gate_auth_protocol_and_limits(tmp_path):
    calls = []

    def on_url(args, ctx):
        calls.append(args)
        return {"ok": True}

    gate = PolicyGate(task_id="t1", local_sidecar=False, flow_dir=tmp_path,
                      handlers={"url_verdict": on_url})
    spec = gate.start()
    try:
        hostport, token = spec.rsplit(":", 1)
        ok = _raw_line(spec, {"v": 1, "token": token, "op": "url_verdict", "args": {"url": "https://example.com"}})
        assert ok.get("ok") is True and len(calls) == 1

        for bad in (
            {"v": 1, "token": "wrong-token", "op": "url_verdict", "args": {}},
            {"v": 2, "token": token, "op": "url_verdict", "args": {}},
            {"v": 1, "token": token, "op": "nope", "args": {}},
            {"v": 1, "token": token, "op": "url_verdict", "args": []},
        ):
            resp = _raw_line(spec, bad)
            assert resp.get("ok") is False and resp.get("code") == "invalid_gate_request"
        assert len(calls) == 1, "rejected gate requests must not invoke op handler"

        # Oversized single line (>64 KiB) and non-JSON line both refused without calling op.
        host, port_s = hostport.split(":")
        for raw in (b"x" * (70 * 1024) + b"\n", b"{not json}\n"):
            with socket.create_connection((host, int(port_s)), timeout=3.0) as sock:
                sock.settimeout(3.0)
                sock.sendall(raw)
                resp = json.loads(sock.recv(4096).decode("utf-8"))
                assert resp.get("ok") is False and resp.get("code") == "invalid_gate_request"
        assert len(calls) == 1
    finally:
        gate.close()


def test_gate_client_real_subprocess_socket_roundtrip(tmp_path):
    def on_ping(args, ctx):
        return {"ok": True, "echo": args.get("x")}

    gate = PolicyGate(task_id="t1", local_sidecar=False, flow_dir=tmp_path,
                      handlers={"dialog_status": on_ping})
    spec = gate.start()
    try:
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(__import__('pathlib').Path.cwd())!r})\n"
            "from tools.browser_use_pb_util import pb_gate_request\n"
            f"out = pb_gate_request({spec!r}, 'dialog_status', {{'x': 7}}, 3.0)\n"
            "print('OUT=' + __import__('json').dumps(out))\n"
        )
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False,
                              encoding="utf-8", errors="replace", timeout=20, cwd=str(__import__('pathlib').Path.cwd()))
        assert proc.returncode == 0, proc.stderr
        line = next(l for l in proc.stdout.splitlines() if l.startswith("OUT="))
        assert json.loads(line[4:]) == {"ok": True, "echo": 7}
    finally:
        gate.close()
    with pytest.raises(PbRefused) as exc_info:
        pb_gate_request(spec, "dialog_status", {}, 1.0)
    assert exc_info.value.code == "policy_gate_unavailable"


def test_gate_binds_owning_profile_scope_on_worker_thread(monkeypatch, tmp_path):
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()
    seen_homes = []

    def fake_eval(url, *, auto_local=False):
        seen_homes.append(str(get_hermes_home()))

    monkeypatch.setattr("tools.browser_url_policy.hybrid_routes_locally", lambda u: False)
    monkeypatch.setattr("tools.browser_url_policy.evaluate_url_safety", fake_eval)

    with bind_profile_scope(str(home_a)):
        gate = PolicyGate(task_id="t1", local_sidecar=False, flow_dir=tmp_path)
        spec = gate.start()
    try:
        # Caller thread switches to profile B; worker must still bind profile A captured at start.
        with bind_profile_scope(str(home_b)):
            resp = pb_gate_request(spec, "url_verdict", {"url": "https://example.com"}, 3.0)
        assert resp.get("ok") is True
        assert seen_homes == [str(home_a)]
    finally:
        gate.close()


def test_url_verdict_single_dns_evaluation_and_route_consistency(monkeypatch, tmp_path):
    hybrid_calls = []
    safety_calls = []
    mode = {"routes_local": True}

    def fake_hybrid(url):
        hybrid_calls.append(url)
        return mode["routes_local"]

    def fake_safety(url, *, auto_local=False):
        safety_calls.append((url, auto_local))
        return {"error": "Blocked: secret url"} if "bad" in url else None

    monkeypatch.setattr("tools.browser_url_policy.hybrid_routes_locally", fake_hybrid)
    monkeypatch.setattr("tools.browser_url_policy.evaluate_url_safety", fake_safety)

    # Non-sidecar batch: private URL routing locally is refused, evaluated once.
    gate = PolicyGate(task_id="t1", local_sidecar=False, flow_dir=tmp_path)
    spec = gate.start()
    try:
        out = pb_gate_request(spec, "url_verdict", {"url": "http://internal.example.com/x"}, 3.0)
        assert out["ok"] is False and out["code"] == "route_mismatch_private_url"
        assert len(hybrid_calls) == 1 and safety_calls == []
    finally:
        gate.close()

    # Sidecar batch with private URL: allowed via auto_local=True, predicate called once.
    hybrid_calls.clear()
    gate2 = PolicyGate(task_id="t1", local_sidecar=True, flow_dir=tmp_path)
    spec2 = gate2.start()
    try:
        out2 = pb_gate_request(spec2, "url_verdict", {"url": "http://internal.example.com/x"}, 3.0)
        assert out2["ok"] is True
        assert len(hybrid_calls) == 1 and safety_calls[-1] == ("http://internal.example.com/x", True)
    finally:
        gate2.close()

    # Non-private on non-sidecar: auto_local=False; policy error redacted & propagated.
    hybrid_calls.clear()
    safety_calls.clear()
    mode["routes_local"] = False
    gate3 = PolicyGate(task_id="t1", local_sidecar=False, flow_dir=tmp_path)
    spec3 = gate3.start()
    try:
        ok3 = pb_gate_request(spec3, "url_verdict", {"url": "https://public.example.com"}, 3.0)
        assert ok3["ok"] is True and safety_calls[-1] == ("https://public.example.com", False)
        err3 = pb_gate_request(spec3, "url_verdict", {"url": "https://bad.example.com"}, 3.0)
        assert err3["ok"] is False and err3["code"] == "url_policy_refused" and "error" in err3
    finally:
        gate3.close()

    # file: scheme refused on host gate too.
    gate4 = PolicyGate(task_id="t1", local_sidecar=False, flow_dir=tmp_path)
    spec4 = gate4.start()
    try:
        raw4 = _raw_line(spec4, {"v": 1, "token": spec4.rsplit(":", 1)[1], "op": "url_verdict",
                                 "args": {"url": "file:///etc/passwd"}})
        assert raw4["ok"] is False and raw4["code"] in ("unsupported_scheme", "url_policy_refused")
    finally:
        gate4.close()


class _FakeDialog:
    def __init__(self, did, dtype, msg):
        self._d = {"id": did, "type": dtype, "message": msg}

    def to_dict(self):
        return dict(self._d)


class _FakeSup:
    def __init__(self, dialogs=(), ok=True, error=None, active=True):
        self._dialogs = list(dialogs)
        self._ok = ok
        self._error = error
        self._active = active
        self.respond_calls = []

    def snapshot(self):
        return SimpleNamespace(pending_dialogs=tuple(self._dialogs), active=self._active)

    def respond_to_dialog(self, action, *, prompt_text=None, dialog_id=None, timeout=10.0):
        self.respond_calls.append({"action": action, "prompt_text": prompt_text,
                                   "dialog_id": dialog_id, "timeout": timeout})
        if not self._ok:
            return {"ok": False, "error": self._error or "no dialog"}
        return {"ok": True, "dialog": {"action": action}}


def _patch_registry(monkeypatch, sup):
    import tools.browser_supervisor as bsup
    reg = SimpleNamespace(get=lambda task_id: sup)
    monkeypatch.setattr(bsup, "SUPERVISOR_REGISTRY", reg)
    return reg


def test_dialog_ops_use_host_supervisor_and_mapping(monkeypatch, tmp_path):
    sup = _FakeSup([_FakeDialog("d1", "prompt", "Enter value")])
    _patch_registry(monkeypatch, sup)

    gate = PolicyGate(task_id="task-d", local_sidecar=True, flow_dir=tmp_path)
    spec = gate.start()
    try:
        status = pb_gate_request(spec, "dialog_status", {}, 3.0)
        assert status["ok"] is True and status["supervisor_attached"] is True
        assert len(status["pending_dialogs"]) == 1
        assert status["pending_dialogs"][0]["id"] == "d1"
        assert sup.respond_calls == [], "dialog_status must be read-only"

        r1 = pb_gate_request(spec, "dialog_respond", {"accept": True, "prompt_text": "hello", "dialog_id": "d1"}, 3.0)
        assert r1["ok"] is True
        assert sup.respond_calls[-1]["action"] == "accept" and sup.respond_calls[-1]["prompt_text"] == "hello"

        r2 = pb_gate_request(spec, "dialog_respond", {"accept": False, "prompt_text": None, "dialog_id": None}, 3.0)
        assert r2["ok"] is True and sup.respond_calls[-1]["action"] == "dismiss"

        # Non-boolean accept refused by gate without touching supervisor
        n = len(sup.respond_calls)
        raw = pb_gate_request(spec, "dialog_respond", {"accept": "yes"}, 3.0)
        assert raw["ok"] is False
        assert len(sup.respond_calls) == n
    finally:
        gate.close()


def test_dialog_failure_and_no_supervisor_errors(monkeypatch, tmp_path):
    _patch_registry(monkeypatch, None)
    gate = PolicyGate(task_id="none", local_sidecar=False, flow_dir=tmp_path)
    spec = gate.start()
    try:
        st = pb_gate_request(spec, "dialog_status", {}, 3.0)
        assert st["ok"] is True and st["pending_dialogs"] == [] and st["supervisor_attached"] is False
        out = pb_gate_request(spec, "dialog_respond", {"accept": True}, 3.0)
        assert out["ok"] is False and out["code"] == "no_supervisor"
    finally:
        gate.close()

    sup = _FakeSup([_FakeDialog("1", "alert", "a"), _FakeDialog("2", "alert", "b")],
                   ok=False, error="2 pending dialogs; specify dialog_id")
    _patch_registry(monkeypatch, sup)
    gate2 = PolicyGate(task_id="t", local_sidecar=False, flow_dir=tmp_path)
    spec2 = gate2.start()
    try:
        out2 = pb_gate_request(spec2, "dialog_respond", {"accept": True}, 3.0)
        assert out2["ok"] is False and out2["code"] == "dialog_error"
        assert "dialog_id" in out2["error"]
    finally:
        gate2.close()
