"""[CN-fork] P-202: Live canonical Gateway contract proof for Desktop v1.1 M1.

Exercises a real ``python -m gateway.run`` daemon with ``multiplex_profiles=True``
(``default`` + ``work`` sibling profile) and a loopback mock LLM server to verify:

1. Originless `/api/ws` handshake using `Sec-WebSocket-Protocol: hermes-gateway-v1, hermes-gateway-ticket.<t>`
   (and rejection when `Origin` is present).
2. Canonical Desktop RPC surface: `runtime.describe`, `session.create` (`source="gui"`,
   `reasoning="high"`, `profile="work"`), `prompt.submit` (`submission_id`),
   `session.events.since` + `session.resume(omit_messages=True)`,
   `session.mutate` (`rename`, `reasoning`, `branch`, plus `revision_conflict`),
   `config.get`/`config.set` (`yolo` with live `session_id`), `session.stats`, `session.detach`.
3. Multi-profile native HTTP via `X-Hermes-Gateway-Ticket` (originless):
   `/api/upload?profile=work`, `/api/chat/file-upload?profile=work` (`filename`),
   per-profile `/api/cron/jobs?profile=default|work` vs rejected `?profile=all`,
   and rejected `POST /api/profiles/active` (confirming Desktop local soft-switch).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from tests.fixtures.child_env import hermes_child_env

ROOT = Path(__file__).resolve().parents[2]
_CHILD_ENV_KEYS = (
    "PATH",
    "LANG",
    "TZ",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "PATHEXT",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)


class _LoopbackModel(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = ""
        if body.get("messages"):
            text = next(
                (m.get("content", "") for m in reversed(body["messages"]) if m["role"] == "user"),
                "",
            )
        choice = {
            "index": 0,
            "message": {"role": "assistant", "content": f"M1_ACK_{text}"},
            "finish_reason": "stop",
        }
        frame = {
            "id": "m1-live",
            "model": body.get("model"),
            "choices": [choice],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        }
        if body.get("stream"):
            choice["delta"] = choice.pop("message")
            payload = ("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode()
            ctype = "text/event-stream"
        else:
            payload = json.dumps(frame).encode()
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _control(home: Path, verb: str, params: dict | None = None) -> dict:
    request = (
        json.dumps({"protocol": 1, "id": 1, "verb": verb, "params": params or {}}).encode() + b"\n"
    )
    if os.name == "nt":
        from gateway.runtime_bootstrap_windows import query_runtime_control

        raw = query_runtime_control(home, request, 2)
    else:
        from gateway.control_socket import resolve_client_socket_path

        sock_path = resolve_client_socket_path(home)
        if sock_path is None:
            raise FileNotFoundError("control socket absent")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(2)
            peer.connect(str(sock_path))
            peer.sendall(request)
            with peer.makefile("rb") as stream:
                raw = stream.readline()
    reply = json.loads(raw.split(b"\n", 1)[0])
    assert reply.get("ok"), reply
    return reply["result"]


def _mint_ticket(home: Path, desc: dict, *, purpose: str, profile_home: Path | None = None, scope: str | None = None) -> str:
    params = {
        "profile_id": str((profile_home or home).resolve()),
        "instance_id": desc["instance_id"],
        "purpose": purpose,
    }
    if scope:
        params["scope"] = scope
    return _control(home, "session-ticket", params)["ticket"]


def _planned_stop(home: Path, proc: subprocess.Popen, desc: dict) -> int:
    from gateway.status import get_process_start_time

    pid = desc["pid"]
    marker = {
        "target_pid": pid,
        "target_start_time": get_process_start_time(pid),
        "stopper_pid": os.getpid(),
        "written_at": datetime.now(UTC).isoformat(),
    }
    (home / ".gateway-planned-stop.json").write_text(json.dumps(marker), encoding="utf-8")
    return proc.wait(timeout=90)


async def _rpc(ws, method: str, **params) -> dict:
    req_id = f"m1-{method}-{time.monotonic_ns()}"
    await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}))
    async with asyncio.timeout(30):
        while True:
            reply = json.loads(await ws.recv())
            if reply.get("id") == req_id:
                return reply


async def _ok(ws, method: str, **params) -> dict:
    reply = await _rpc(ws, method, **params)
    assert "result" in reply, (method, reply)
    return reply["result"]


def test_m1_desktop_canonical_ws_and_multiplex_native_http_live(tmp_path: Path) -> None:
    model_server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackModel)
    thread = threading.Thread(target=model_server.serve_forever, daemon=True)
    thread.start()
    try:
        home = tmp_path / "state"
        user = tmp_path / "user"
        work = home / "profiles" / "work"
        home.mkdir(mode=0o700)
        user.mkdir()
        work.mkdir(parents=True)

        model_url = f"http://127.0.0.1:{model_server.server_port}/v1"
        base_cfg = {
            "model": {"provider": "custom", "default": "m1-test-model", "base_url": model_url},
            "auxiliary": {"title_generation": {"enabled": False}},
            "platform_toolsets": {"cli": []},
        }
        (home / "config.yaml").write_text(
            json.dumps({**base_cfg, "gateway": {"multiplex_profiles": True}}),
            encoding="utf-8",
        )
        (work / "config.yaml").write_text(json.dumps(base_cfg), encoding="utf-8")

        env = hermes_child_env(_CHILD_ENV_KEYS)
        env.update(
            HOME=str(user),
            USERPROFILE=str(user),
            HERMES_HOME=str(home),
            PYTHONPATH=str(ROOT),
            PYTHONUNBUFFERED="1",
            OPENAI_API_KEY="loopback-only",
            OPENAI_BASE_URL=model_url,
        )

        with (tmp_path / "gateway.log").open("w+", encoding="utf-8", errors="replace") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "gateway.run"],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                desc: dict = {}
                deadline = time.monotonic() + 90
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        desc = _control(home, "identify")
                        if desc.get("state") == "ready":
                            break
                    except (OSError, ValueError, AssertionError):
                        pass
                    time.sleep(0.1)
                log.flush()
                log.seek(0)
                assert desc.get("state") == "ready", (desc, proc.poll(), log.read()[-4000:])
                served = {p["profile_id"] for p in desc["served_profiles"]}
                assert str(home.resolve()) in served and str(work.resolve()) in served, desc

                # 1. Canonical WS handshake + Desktop M1 protocol surface on sibling `work` profile
                async def exercise_ws() -> str:
                    ws_url = desc["api_origin"].replace("http:", "ws:") + "/api/ws"
                    rejected_ticket = _mint_ticket(
                        home, desc, purpose="interactive", scope="host"
                    )
                    with pytest.raises(InvalidStatus):
                        async with connect(
                            ws_url,
                            subprotocols=[
                                "hermes-gateway-v1",
                                f"hermes-gateway-ticket.{rejected_ticket}",
                            ],
                            origin="http://evil.example",
                            open_timeout=15,
                        ):
                            pass

                    host_ticket = _mint_ticket(home, desc, purpose="interactive", scope="host")
                    async with connect(
                        ws_url,
                        subprotocols=[
                            "hermes-gateway-v1",
                            f"hermes-gateway-ticket.{host_ticket}",
                        ],
                        open_timeout=20,
                    ) as ws:
                        assert ws.subprotocol == "hermes-gateway-v1"

                        described = await _ok(ws, "runtime.describe")
                        assert described["instance_id"] == desc["instance_id"]
                        assert "session-authority-v1" in desc["capabilities"]
                        assert "durable-admission-v1" in described["capabilities"]
                        assert "event-replay-v1" in described["capabilities"]

                        created = await _ok(
                            ws,
                            "session.create",
                            source="gui",
                            reasoning="high",
                            profile="work",
                            cwd=str(work),
                        )
                        sid = created["session_id"]
                        assert created.get("info", {}).get("desktop_protocol") == "hermes-gateway-v1"

                        initial = await _ok(
                            ws, "session.resume", session_id=sid, omit_messages=True, profile="work"
                        )
                        sub_id = initial["subscription_id"]
                        init_seq = initial["last_sequence"]
                        replay_epoch = initial["replay_epoch"]

                        admitted = await _ok(
                            ws,
                            "prompt.submit",
                            session_id=sid,
                            submission_id="m1-sub-1",
                            text="HELLO_WORK",
                            profile="work",
                        )
                        assert admitted["status"] == "queued", admitted

                        async with asyncio.timeout(45):
                            while True:
                                frame = json.loads(await ws.recv())
                                params = frame.get("params", {})
                                if (
                                    frame.get("method") == "event"
                                    and params.get("type") == "message.complete"
                                ):
                                    assert "M1_ACK_HELLO_WORK" in params["payload"]["text"]
                                    break

                        # Reconnect replay on a NEW socket: verify an intentionally mismatched
                        # replay_epoch forces snapshot_required while the session's replay_epoch
                        # replays the missed turn events cleanly.
                        reconnect_ticket = _mint_ticket(
                            home, desc, purpose="interactive", scope="host"
                        )
                        async with connect(
                            ws_url,
                            subprotocols=[
                                "hermes-gateway-v1",
                                f"hermes-gateway-ticket.{reconnect_ticket}",
                            ],
                            open_timeout=20,
                        ) as ws2:
                            assert ws2.subprotocol == "hermes-gateway-v1"
                            await _ok(ws2, "runtime.describe")
                            mismatched_epoch = f"{replay_epoch}-mismatched"
                            wrong_epoch = await _ok(
                                ws2,
                                "session.events.since",
                                session_id=sid,
                                last_sequence=init_seq,
                                replay_epoch=mismatched_epoch,
                                profile="work",
                            )
                            assert wrong_epoch.get("snapshot_required") is True, wrong_epoch
                            assert wrong_epoch.get("events") == [], wrong_epoch
                            replayed = await _ok(
                                ws2,
                                "session.events.since",
                                session_id=sid,
                                last_sequence=init_seq,
                                replay_epoch=replay_epoch,
                                profile="work",
                            )
                            assert replayed.get("snapshot_required") is False, replayed
                            assert any(
                                e["type"] == "message.complete" for e in replayed["events"]
                            ), replayed
                            snap = await _ok(
                                ws2,
                                "session.resume",
                                session_id=sid,
                                omit_messages=True,
                                profile="work",
                            )

                        # session.mutate: rename, reasoning, revision_conflict, branch
                        renamed = await _ok(
                            ws,
                            "session.mutate",
                            session_id=sid,
                            request_id="m1-rename",
                            expected_revision=snap["revision"],
                            operation="rename",
                            payload={"title": "M1 Work Title"},
                            profile="work",
                        )
                        assert renamed["revision"] > snap["revision"]

                        stale = await _rpc(
                            ws,
                            "session.mutate",
                            session_id=sid,
                            request_id="m1-rename-stale",
                            expected_revision=snap["revision"],
                            operation="rename",
                            payload={"title": "Should Conflict"},
                            profile="work",
                        )
                        assert "error" in stale and "revision_conflict" in stale["error"]["message"]

                        reasoned = await _ok(
                            ws,
                            "session.mutate",
                            session_id=sid,
                            request_id="m1-reasoning",
                            expected_revision=renamed["revision"],
                            expected_generation=renamed["execution_generation"],
                            operation="reasoning",
                            payload={"effort": "medium"},
                            profile="work",
                        )
                        assert reasoned["revision"] >= renamed["revision"]

                        branched = await _ok(
                            ws,
                            "session.mutate",
                            session_id=sid,
                            request_id="m1-branch",
                            expected_revision=reasoned["revision"],
                            expected_generation=reasoned["execution_generation"],
                            operation="branch",
                            payload={},
                            profile="work",
                        )
                        assert branched["branched_session_id"] != sid

                        # config.get / config.set (yolo) with live session_id
                        yolo_before = await _ok(
                            ws, "config.get", session_id=sid, key="yolo", profile="work"
                        )
                        assert "value" in yolo_before
                        yolo_after = await _ok(
                            ws,
                            "config.set",
                            session_id=sid,
                            key="yolo",
                            value=True,
                            profile="work",
                        )
                        assert yolo_after.get("value") in (True, "1", "true"), yolo_after

                        # session.stats + session.detach
                        stats = await _ok(ws, "session.stats", session_id=sid, profile="work")
                        assert isinstance(stats, dict)
                        detached = await _ok(
                            ws,
                            "session.detach",
                            session_id=sid,
                            subscription_id=sub_id,
                            end_reason="close",
                            profile="work",
                        )
                        assert detached.get("detached") is True
                        return sid

                sid = asyncio.run(exercise_ws())

                # 2. Multi-profile Native HTTP via X-Hermes-Gateway-Ticket (originless)
                with httpx.Client(base_url=desc["api_origin"], trust_env=False, timeout=20) as http:
                    # Origin header must be rejected on native HTTP
                    origin_resp = http.get(
                        "/api/status",
                        headers={
                            "X-Hermes-Gateway-Ticket": _mint_ticket(
                                home, desc, purpose="native-http", profile_home=home
                            ),
                            "Origin": "http://localhost:3000",
                        },
                    )
                    assert origin_resp.status_code in (401, 403), origin_resp.text

                    # POST /api/upload?profile=work stores inside work/uploads/<sid>
                    up_resp = http.post(
                        "/api/upload",
                        params={"profile": "work"},
                        data={"session_id": sid},
                        files={"file": ("report.txt", b"work-payload", "text/plain")},
                        headers={
                            "X-Hermes-Gateway-Ticket": _mint_ticket(
                                home, desc, purpose="native-http", profile_home=work
                            )
                        },
                    )
                    assert up_resp.status_code == 200, up_resp.text
                    up_path = Path(up_resp.json()["path"])
                    assert up_path.resolve().is_relative_to((work / "uploads" / sid).resolve())
                    assert not (home / "uploads" / sid).exists()

                    # Cross-profile multipart form field under a `default` ticket must return 403
                    up_cross = http.post(
                        "/api/upload",
                        data={"session_id": sid, "profile": "work"},
                        files={"file": ("escape.txt", b"nope", "text/plain")},
                        headers={
                            "X-Hermes-Gateway-Ticket": _mint_ticket(
                                home, desc, purpose="native-http", profile_home=home
                            )
                        },
                    )
                    assert up_cross.status_code == 403, up_cross.text

                    # Private `gateway` surface intentionally keeps browser-only `/api/chat/file-upload` off (404);
                    # native Desktop uses `/api/upload?profile=...` above, while `webapp` enables `browser_files=True`.
                    chat_up = http.post(
                        "/api/chat/file-upload",
                        params={"profile": "work"},
                        files={"file": ("shot.png", b"\x89PNG\r\n\x1a\n0000", "image/png")},
                        headers={
                            "X-Hermes-Gateway-Ticket": _mint_ticket(
                                home, desc, purpose="native-http", profile_home=work
                            )
                        },
                    )
                    assert chat_up.status_code == 404, chat_up.text

                    # /api/cron/jobs?profile=all rejected; per-profile fan-out succeeds
                    cron_all = http.get(
                        "/api/cron/jobs",
                        params={"profile": "all"},
                        headers={
                            "X-Hermes-Gateway-Ticket": _mint_ticket(
                                home, desc, purpose="native-http", profile_home=home
                            )
                        },
                    )
                    assert cron_all.status_code == 403, cron_all.text

                    for prof_name, prof_home in (("default", home), ("work", work)):
                        cron_one = http.get(
                            "/api/cron/jobs",
                            params={"profile": prof_name},
                            headers={
                                "X-Hermes-Gateway-Ticket": _mint_ticket(
                                    home, desc, purpose="native-http", profile_home=prof_home
                                )
                            },
                        )
                        assert cron_one.status_code == 200, (prof_name, cron_one.text)

                    # POST /api/profiles/active is refused on canonical Gateway
                    active_resp = http.post(
                        "/api/profiles/active",
                        json={"profile": "work"},
                        headers={
                            "X-Hermes-Gateway-Ticket": _mint_ticket(
                                home, desc, purpose="native-http", profile_home=home
                            )
                        },
                    )
                    assert active_resp.status_code == 403, active_resp.text

                assert _planned_stop(home, proc, desc) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=20)
    finally:
        model_server.shutdown()
        model_server.server_close()
        thread.join(timeout=5)
