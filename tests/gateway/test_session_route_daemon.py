"""[CN-fork] P-209: exercise the native WebSocket, real AIAgent and loopback inference transport."""
import asyncio
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import threading

from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket


class RouteModel(Model):
    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if self.server.fail_primary and json.loads(data).get("model") == "primary":
            self.server.failed += 1
            error = b'{"error":{"message":"model not found","code":"model_not_found"}}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error)))
            self.end_headers()
            self.wfile.write(error)
            return
        self.rfile = BytesIO(data)
        super().do_POST()


@contextmanager
def serving(tmp_path, monkeypatch, fallback=False):
    home, user = tmp_path / "state", tmp_path / "user"
    home.mkdir(mode=0o700)
    user.mkdir()
    for key, value in (("HOME", user), ("USERPROFILE", user), ("HERMES_HOME", home)):
        monkeypatch.setenv(key, str(value))
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(("127.0.0.1", 0), RouteModel)
    server.requests, server.fail_primary, server.failed = [], fallback, 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    config = {"gateway": {"multiplex_profiles": False}, "terminal": {"cwd": str(home)},
              "model": {"default": "primary", "provider": "custom:strata", "base_url": url},
              "providers": {"strata": {"base_url": url, "name": "Strata", "api_key": "test-key"}},
              "auxiliary": {"title_generation": {"enabled": False}}, "platform_toolsets": {"gui": []}}
    if fallback:
        config["fallback_model"] = {"provider": "custom:strata", "model": "backup", "base_url": url}
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    env = child_env() | dict(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
                             PYTHONPATH=str(root), OPENAI_API_KEY="test-key", OPENAI_BASE_URL=url,
                             PYTHONUNBUFFERED="1")
    try:
        with daemon(root, home, env, barrier=True, fixture="route_guard_daemon.py") as (_, desc):
            yield server, home, desc
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def stored(home, sid):
    with closing(sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)) as db:
        row = db.execute("SELECT model, model_config FROM sessions WHERE id=?", (sid,)).fetchone()
        messages = db.execute("SELECT id,role,content FROM messages WHERE session_id=? ORDER BY id", (sid,)).fetchall()
    return row[0], json.loads(row[1]), messages


async def create(ws, home):
    reply = await rpc(ws, "session.create", request_id="route", source="gui", cwd=str(home),
                      follow_profile_config=True, toolsets=[])
    assert "result" in reply, reply
    return reply["result"]


async def turn(ws, session, message, **params):
    sid = session["session_id"]
    token = session["info"]["route"]["token"]
    reply = await rpc(ws, "prompt.submit", session_id=sid, submission_id=message, expected_route=token, text=message, **params)
    assert "result" in reply, reply
    admission = reply["result"]["admission_id"]
    async with asyncio.timeout(45):
        while True:
            params = json.loads(await ws.recv()).get("params", {})
            if params.get("type") == "message.complete":
                break
    result = await rpc(ws, "session.events.since", session_id=sid,
                       replay_epoch=session["replay_epoch"], last_sequence=session["last_sequence"])
    return {item["type"]: item["payload"] for item in result["result"]["events"]
            if item.get("admission_id") == admission or item["payload"].get("admission_id") == admission}


def test_expected_route_allows_only_the_explicit_one_turn_override(tmp_path, monkeypatch):
    with serving(tmp_path, monkeypatch) as (server, home, desc):
        async def exercise():
            async with websocket(home, desc) as ws:
                session = await create(ws, home)
                sid = session["session_id"]
                override = {"model": "one-turn", "provider": "custom:strata"}
                events = await turn(ws, session, "ONCE", model_override=override)
                assert events["message.complete"]["status"] == "complete", events
                assert events["message.complete"]["executed_route"]["model"] == "one-turn"
                assert not events["message.complete"]["fallback_from"]
                assert stored(home, sid)[0] == "primary"
                assert (await turn(ws, session, "NEXT"))["message.complete"]["status"] == "complete"
                assert [row["model"] for row in server.requests] == ["one-turn", "primary"]

        asyncio.run(exercise())


def test_cached_agent_and_post_acquisition_drift(tmp_path, monkeypatch):
    with serving(tmp_path, monkeypatch) as (server, home, desc):
        async def exercise():
            async with websocket(home, desc) as ws:
                session = await create(ws, home)
                sid = session["session_id"]
                events = await turn(ws, session, "FIRST")
                assert events["message.complete"]["status"] == "complete", events
                current = (await rpc(ws, "session.resume", session_id=sid))["result"]
                result = await rpc(ws, "session.mutate", session_id=sid, request_id="same",
                                   expected_generation=current["execution_generation"], expected_revision=current["revision"],
                                   operation="model", payload={"model": "primary", "provider": "custom:strata"})
                assert "result" in result, result
                assert result["result"]["route"]["token"] == session["info"]["route"]["token"]
                assert (await turn(ws, session, "SECOND"))["message.complete"]["status"] == "complete"
                before = stored(home, sid)[2]
                events = await turn(ws, session, "DRIFT_TEST")
                assert events["error"]["code"] == 4009 and events["error"]["reason"] == "route_mismatch", events
                assert events["message.complete"]["outcome"] == "failed"
                assert stored(home, sid)[2] == before

        asyncio.run(exercise())
        records = [json.loads(line) for line in (home / "acquired.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [record[1] for record in records] == [False, True, True], records
        assert len({record[0] for record in records}) == 1
        assert [request["model"] for request in server.requests] == ["primary", "primary"]
        prompts = [request["messages"][0]["content"].encode() for request in server.requests]
        assert prompts[0] == prompts[1]


def test_user_fallback_is_visible_and_primary_survives(tmp_path, monkeypatch):
    with serving(tmp_path, monkeypatch, fallback=True) as (server, home, desc):
        async def exercise():
            async with websocket(home, desc) as ws:
                session = await create(ws, home)
                sid = session["session_id"]
                events = await turn(ws, session, "FALLBACK")
                start, complete = events["message.start"], events["message.complete"]
                assert start["executed_route"]["model"] == "primary" and start["fallback_from"] is None
                assert complete["status"] == "complete", complete
                assert complete["executed_route"]["model"] == "backup"
                assert complete["fallback_from"] == {"model": "primary", "provider": "custom:strata"}
                model, saved, _ = stored(home, sid)
                runtime = saved["gateway_runtime"]
                assert model == saved["model"] == runtime["model"] == "primary"
                assert runtime["fallback_active"] and runtime["last_turn_fallback"]["model"] == "backup"
                assert (await rpc(ws, "session.stats", session_id=sid))["result"]["model"] == "primary"
                server.fail_primary = False
                again = await turn(ws, session, "RECOVER")
                assert again["message.complete"]["executed_route"]["model"] == "primary"

        asyncio.run(exercise())
        assert server.failed > 0
        assert [request["model"] for request in server.requests] == ["backup", "primary"]
