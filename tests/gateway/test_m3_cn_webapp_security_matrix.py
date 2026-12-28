"""M3 live-process CN-native Webapp browser security matrix against real ``python -m gateway.run``.

Verifies end-to-end on a live managed Gateway serving a staged ``HERMES_WEBAPP_DIST`` over LAN
with Basic Auth only (zero Nous Portal account):
1. ``webapp-status`` control verb reports serving, ``auth_required=True``, ``"basic"`` provider,
   and ``bind_host="0.0.0.0"``.
2. Unauthenticated ``GET /`` redirects to ``/login`` with no HTML session token leak.
3. Password login rejects wrong credentials (401) and issues HttpOnly session cookies on valid login.
4. Authenticated ``GET /`` injects ``window.__HERMES_UI_SURFACE__="webapp"`` and
   ``window.__HERMES_AUTH_REQUIRED__=true``, never injects ``__HERMES_SESSION_TOKEN__``, and sets
   CSP with ``base-uri 'none'``, ``frame-ancestors 'none'``, and a SHA-256 script hash.
5. Cross-origin cookie write is rejected 403 (``own_origin_cookie_writes``).
6. ``POST /api/webapp/socket-ticket?socket=gateway`` mints a single-use ticket accepted on ``/api/ws``
   only with dual subprotocols ``["hermes-gateway-v1", "hermes-gateway-ticket.<t>"]`` (single
   subprotocol and ticket replay both rejected).
7. ``GET /assets/webapp-preview.html`` serves sandboxed preview CSP (``sandbox allow-scripts``,
   ``frame-ancestors 'self'``).
8. Browser session is refused (403) on ``/api/webapp-access/*``.
9. Owner-only ``POST /api/webapp-access/sign-out`` (originless ``X-Hermes-Gateway-Ticket``)
   immediately revokes browser cookies and closes live browser WebSockets.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

import pytest

websockets = pytest.importorskip("websockets")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


def _make_clean_env(
    user_home: Path,
    home: Path,
    runtime_dir: Path,
    lock_dir: Path,
    webapp_dist: Path,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("HERMES_", "GATEWAY_"))
    }
    env["HOME"] = str(user_home)
    env["USERPROFILE"] = str(user_home)
    env["HERMES_HOME"] = str(home)
    env["HERMES_GATEWAY_RUNTIME_DIR"] = str(runtime_dir)
    env["HERMES_GATEWAY_LOCK_DIR"] = str(lock_dir)
    env["HERMES_DESKTOP_MANAGED"] = "1"
    env["HERMES_WEBAPP_DIST"] = str(webapp_dist)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env["HERMES_NONINTERACTIVE"] = "1"
    env["GATEWAY_MULTIPLEX_PROFILES"] = "1"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _control_call(home: Path, verb: str, params: dict | None = None) -> dict:
    from gateway.control_socket import resolve_client_socket_path

    sock_path = resolve_client_socket_path(home)
    if sock_path is None:
        raise FileNotFoundError("control socket absent")
    request = (
        json.dumps({"protocol": 1, "id": 1, "verb": verb, "params": params or {}}).encode() + b"\n"
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(5.0)
        peer.connect(str(sock_path))
        peer.sendall(request)
        with peer.makefile("rb") as stream:
            raw = stream.readline()
    return json.loads(raw.split(b"\n", 1)[0])


def _mint_native_ticket(home: Path, instance_id: str, purpose: str = "native-http") -> str:
    resp = _control_call(
        home,
        "session-ticket",
        {
            "profile_id": str(home),
            "instance_id": instance_id,
            "purpose": purpose,
        },
    )
    assert resp.get("ok"), resp
    return resp["result"]["ticket"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_request(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with opener.open(req, timeout=8) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read().decode("utf-8", errors="replace")


def _wait_gateway_ready(home: Path, proc: subprocess.Popen, log_path: Path, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
            raise AssertionError(f"gateway exited early ({proc.returncode}):\n{out[-3000:]}")
        try:
            resp = _control_call(home, "identify")
            if resp.get("ok"):
                ep = resp.get("result") or {}
                wstatus = _control_call(home, "webapp-status")
                if (
                    ep.get("state") == "ready"
                    and wstatus.get("ok")
                    and (wstatus.get("result") or {}).get("state") == "serving"
                ):
                    wauth = _control_call(home, "webapp-auth-status")
                    return {
                        "identify": ep,
                        "webapp_status": wstatus["result"],
                        "webapp_auth_status": (wauth.get("result") or {}) if wauth.get("ok") else {},
                    }
        except Exception:
            pass
        time.sleep(0.25)
    out = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    raise AssertionError(f"gateway did not reach webapp serving state in time:\n{out[-3000:]}")


def _planned_stop(home: Path, proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    marker = home / ".gateway-planned-stop.json"
    marker.write_text(
        json.dumps(
            {
                "target_pid": proc.pid,
                "target_start_time": None,
                "stopper_pid": os.getpid(),
                "written_at": "2026-12-27T15:30:00Z",
            }
        ),
        encoding="utf-8",
    )
    proc.terminate()
    try:
        proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.platforms("posix")
def test_live_cn_webapp_basic_auth_security_matrix():
    from plugins.dashboard_auth.basic import hash_password

    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="hgw-m3-", dir="/tmp") as tmp:
        root = Path(tmp).resolve()
        user_home = root / "user"
        home = root / "managed-home"
        runtime_dir = root / "runtime"
        lock_dir = root / "locks"
        webapp_dist = root / "webapp-dist"
        for d in (user_home, home, runtime_dir, lock_dir, webapp_dist / "assets"):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)

        (webapp_dist / "index.html").write_text(
            '<!doctype html><html><head><title>Hermes CN</title></head>'
            '<body><div id="root"></div><script type="module" src="./assets/app-v1.js"></script></body></html>',
            encoding="utf-8",
        )
        (webapp_dist / "assets" / "app-v1.js").write_text("console.log('hermes-cn-m3');\n", encoding="utf-8")

        pw_hash = hash_password("cn-m3-strong-pass")
        config_yaml = (
            "webapp:\n"
            "  enabled: true\n"
            "  host: '0.0.0.0'\n"
            f"  port: {port}\n"
            "dashboard:\n"
            "  basic_auth:\n"
            "    username: 'admin'\n"
            f"    password_hash: '{pw_hash}'\n"
            "    secret: 'm3-test-signing-secret-0123456789abcdef'\n"
        )
        (home / "config.yaml").write_text(config_yaml, encoding="utf-8")

        env = _make_clean_env(user_home, home, runtime_dir, lock_dir, webapp_dist)
        log_path = root / "gateway.log"
        log_file = log_path.open("w+", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            [sys.executable, "-m", "gateway.run"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=str(Path(__file__).resolve().parents[2]),
        )
        try:
            ready = _wait_gateway_ready(home, proc, log_path)
            ep = ready["identify"]
            ws_status = ready["webapp_status"]
            ws_auth = ready["webapp_auth_status"]
            assert ws_status["state"] == "serving"
            assert ws_status["bind_host"] == "0.0.0.0"
            assert ws_auth["auth_required"] is True
            assert "basic" in ws_auth["auth_providers"]

            origin = f"http://127.0.0.1:{port}"
            instance_id = ep["instance_id"]

            # 1. Unauthenticated browser request redirects to /login with zero session token leak.
            anon_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            code, hdrs, body = _http_request(anon_opener, f"{origin}/")
            assert code == 302, (code, hdrs, body[:400])
            assert "/login" in hdrs.get("location", "")
            assert "__HERMES_SESSION_TOKEN__" not in body

            # 2. Password login rejects bad credentials and issues session cookies on good credentials.
            jar = CookieJar()
            browser = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPCookieProcessor(jar),
                _NoRedirect(),
            )
            bad_code, _, _ = _http_request(
                browser,
                f"{origin}/auth/password-login",
                method="POST",
                headers={"Content-Type": "application/json", "Origin": origin},
                body=json.dumps({"provider": "basic", "username": "admin", "password": "wrong"}).encode(),
            )
            assert bad_code == 401

            ok_code, _, _ = _http_request(
                browser,
                f"{origin}/auth/password-login",
                method="POST",
                headers={"Content-Type": "application/json", "Origin": origin},
                body=json.dumps(
                    {"provider": "basic", "username": "admin", "password": "cn-m3-strong-pass"}
                ).encode(),
            )
            assert ok_code == 200
            assert len(list(jar)) >= 1

            # 3. Authenticated GET / carries webapp surface + auth_required, no token, and strict CSP.
            idx_code, idx_hdrs, idx_html = _http_request(browser, f"{origin}/")
            assert idx_code == 200
            assert 'window.__HERMES_UI_SURFACE__="webapp"' in idx_html
            assert "window.__HERMES_AUTH_REQUIRED__=true" in idx_html
            assert "__HERMES_SESSION_TOKEN__" not in idx_html
            csp = idx_hdrs.get("content-security-policy", "")
            assert "base-uri 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            assert "'sha256-" in csp

            # 4. Preview document asset exposes sandboxed CSP.
            prev_code, prev_hdrs, _ = _http_request(browser, f"{origin}/assets/webapp-preview.html")
            assert prev_code == 200
            prev_csp = prev_hdrs.get("content-security-policy", "")
            assert "sandbox allow-scripts" in prev_csp
            assert "frame-ancestors 'self'" in prev_csp

            # 5. Cross-origin cookie write is refused 403.
            xorigin_code, _, _ = _http_request(
                browser,
                f"{origin}/api/webapp/socket-ticket?socket=gateway",
                method="POST",
                headers={"Origin": "http://evil.example"},
                body=b"",
            )
            assert xorigin_code == 403

            # 6. Signed-in browser cannot touch owner-only /api/webapp-access/*.
            assert _http_request(browser, f"{origin}/api/webapp-access/status")[0] == 403
            assert (
                _http_request(
                    browser,
                    f"{origin}/api/webapp-access/password",
                    method="POST",
                    headers={"Content-Type": "application/json", "Origin": origin},
                    body=json.dumps({"username": "x", "password": "y"}).encode(),
                )[0]
                == 403
            )

            # 7. Same-origin cookie mints single-use gateway WS ticket; dual subprotocols work,
            #    single subprotocol fails, replay fails, and owner sign-out closes live WS + revokes cookies.
            t_code, _, t_body = _http_request(
                browser,
                f"{origin}/api/webapp/socket-ticket?socket=gateway",
                method="POST",
                headers={"Origin": origin},
                body=b"",
            )
            assert t_code == 200, t_body
            ws_ticket = json.loads(t_body)["ticket"]
            assert ws_ticket

            async def _exercise_ws_and_revocation():
                ws_url = f"ws://127.0.0.1:{port}/api/ws"
                # Single ticket subprotocol without base protocol must fail.
                with pytest.raises(Exception):
                    async with websockets.connect(
                        ws_url,
                        subprotocols=[f"hermes-gateway-ticket.{ws_ticket}"],
                        origin=origin,
                        proxy=None,
                    ):
                        pass

                # Dual subprotocols succeed on live gateway.
                async with websockets.connect(
                    ws_url,
                    subprotocols=["hermes-gateway-v1", f"hermes-gateway-ticket.{ws_ticket}"],
                    origin=origin,
                    proxy=None,
                ) as ws:
                    assert ws.subprotocol == "hermes-gateway-v1"
                    await ws.send(json.dumps({"id": "1", "method": "runtime.describe", "params": {}}))
                    # Read until id == "1" (skipping gateway.ready event frame if emitted first).
                    deadline = time.monotonic() + 8.0
                    described = False
                    while time.monotonic() < deadline:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        msg = json.loads(raw)
                        if msg.get("id") == "1":
                            assert "result" in msg
                            described = True
                            break
                    assert described

                    # Replay of the consumed single-use ticket must be rejected.
                    with pytest.raises(Exception):
                        async with websockets.connect(
                            ws_url,
                            subprotocols=["hermes-gateway-v1", f"hermes-gateway-ticket.{ws_ticket}"],
                            origin=origin,
                            proxy=None,
                        ):
                            pass

                    # Native Desktop owner invokes /api/webapp-access/sign-out?profile=default (originless ticket).
                    native_ticket = _mint_native_ticket(home, instance_id, "native-http")
                    so_code, _, so_body = _http_request(
                        anon_opener,
                        f"{origin}/api/webapp-access/sign-out?profile=default",
                        method="POST",
                        headers={"X-Hermes-Gateway-Ticket": native_ticket},
                        body=b"",
                    )
                    assert so_code == 200, so_body
                    so_json = json.loads(so_body)
                    assert so_json["ok"] is True
                    assert so_json["revoked"]["signed_out"] is True
                    assert so_json["revoked"]["connections_closed"] >= 1

                    # The live browser WS must close promptly with 4401 upon sign-out
                    # (never silently treat asyncio.TimeoutError as a close).
                    with pytest.raises(websockets.exceptions.ConnectionClosed) as closed_exc:
                        await asyncio.wait_for(ws.recv(), timeout=5.0)
                    close_code = (
                        closed_exc.value.rcvd.code
                        if getattr(closed_exc.value, "rcvd", None) is not None
                        else getattr(ws, "close_code", None)
                    )
                    assert close_code == 4401, (closed_exc.value, close_code)

            asyncio.run(_exercise_ws_and_revocation())

            # 8. Browser cookie session is now revoked (next /api/config returns 401).
            after_code, _, _ = _http_request(browser, f"{origin}/api/config")
            assert after_code == 401
        finally:
            _planned_stop(home, proc)
            log_file.close()
