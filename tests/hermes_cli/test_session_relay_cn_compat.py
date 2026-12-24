"""Behaviour-contract tests for CN-fork protocol compatibility across ``SessionRelay``
and the canonical gateway (CXV-07 / P-159).

Verifies that CN Desktop frames carrying fork-only fields (``prompt.submit`` ``client_message_id``,
``session.resume`` ``since_seq``/``since_session_id``/``epoch``, ``model.options`` ``slug_filter``,
and legacy ``session.interrupt``/``session.redirect``/``session.steer`` without
``execution_generation``) validate against the real canonical Pydantic contracts and succeed
through a real ``AuthorityConnection`` + SQLite-backed ``SessionAuthority``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from hermes_cli import web_server_session_relay as relay_mod
from hermes_cli.web_server_session_relay_prompts import OldPromptWire
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tui_gateway.contracts.canonical_sessions import (
    CanonicalCorrectionParams,
    CanonicalInterruptParams,
    CanonicalResumeParams,
    CanonicalSubmitParams,
)
from tui_gateway.contracts.registry import CANONICAL_METHODS


def _fix(method: str, params: dict) -> dict:
    raw = json.dumps({"jsonrpc": "2.0", "id": 11, "method": method, "params": params})
    return json.loads(relay_mod.fix_up_old_shape(raw))


class TestFixUpOldShapeCnCompat:
    def test_prompt_submit_strips_client_message_id_and_promotes_to_submission_id(self):
        fixed = _fix("prompt.submit", {
            "session_id": "s1",
            "text": "hello from cn desktop",
            "client_message_id": "cm-abc-123",
            "queued": True,
        })
        assert "client_message_id" not in fixed["params"]
        assert fixed["params"]["submission_id"] == "cm-abc-123"
        validated = CanonicalSubmitParams.model_validate(fixed["params"])
        assert validated.session_id == "s1"
        assert validated.text == "hello from cn desktop"
        assert validated.submission_id == "cm-abc-123"
        assert validated.queued is True

    @pytest.mark.parametrize("id_key", ["submission_id", "input_id"])
    def test_prompt_submit_strips_client_message_id_when_canonical_id_already_present(self, id_key):
        fixed = _fix("prompt.submit", {
            "session_id": "s1",
            "text": "hi",
            id_key: "existing-id",
            "client_message_id": "cm-extra",
        })
        assert "client_message_id" not in fixed["params"]
        assert fixed["params"][id_key] == "existing-id"
        validated = CanonicalSubmitParams.model_validate(fixed["params"])
        assert getattr(validated, id_key) == "existing-id"

    @pytest.mark.parametrize("bad_cmid", ["", "   ", None])
    def test_prompt_submit_empty_client_message_id_mints_relay_submission_id(self, bad_cmid):
        fixed = _fix("prompt.submit", {
            "session_id": "s1",
            "text": "hi",
            "client_message_id": bad_cmid,
        })
        assert "client_message_id" not in fixed["params"]
        assert fixed["params"]["submission_id"].startswith("relay-")
        CanonicalSubmitParams.model_validate(fixed["params"])

    def test_prompt_submit_without_client_message_id_preserves_existing_contract(self):
        canonical = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "prompt.submit",
            "params": {"session_id": "s1", "text": "hi", "submission_id": "sub-1"},
        })
        assert relay_mod.fix_up_old_shape(canonical) is canonical

        legacy = _fix("prompt.submit", {"session_id": "s1", "text": "hi"})
        assert legacy["params"]["submission_id"].startswith("relay-")
        CanonicalSubmitParams.model_validate(legacy["params"])

    def test_session_resume_strips_cn_replay_fields_and_validates_canonically(self):
        fixed = _fix("session.resume", {
            "session_id": "s1",
            "profile": "work",
            "since_seq": 42,
            "since_session_id": "s1",
            "epoch": "ep-1",
        })
        assert fixed["params"] == {"session_id": "s1", "profile": "work"}
        validated = CanonicalResumeParams.model_validate(fixed["params"])
        assert validated.session_id == "s1"
        assert validated.profile == "work"

    def test_session_resume_lazy_and_cn_fields_both_adapted(self):
        fixed = _fix("session.resume", {
            "session_id": "s1",
            "lazy": True,
            "since_seq": 7,
            "epoch": "ep-2",
        })
        assert fixed["params"] == {"session_id": "s1", "omit_messages": False}
        CanonicalResumeParams.model_validate(fixed["params"])

    def test_canonical_session_resume_passes_through_untouched(self):
        canonical = json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session.resume",
            "params": {"session_id": "s1", "omit_messages": True},
        })
        assert relay_mod.fix_up_old_shape(canonical) is canonical


class TestOldPromptWireExecutionGeneration:
    def test_tracks_generation_from_resume_and_events_and_fills_interrupt_and_redirect(self):
        wire = OldPromptWire()

        resume_reply = json.dumps({
            "jsonrpc": "2.0", "id": 1,
            "result": {"session_id": "s1", "execution_generation": 3, "running": False},
        })
        assert wire.to_client(resume_reply) == resume_reply

        turn_event = json.dumps({
            "jsonrpc": "2.0", "method": "event",
            "params": {
                "type": "message.delta", "session_id": "s1",
                "execution_generation": 4, "payload": {"delta": "hi"},
            },
        })
        assert wire.to_client(turn_event) == turn_event

        interrupt_sent, interrupt_reply = wire.to_gateway(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session.interrupt",
            "params": {"session_id": "s1"},
        }))
        assert interrupt_reply is None
        interrupt_params = json.loads(interrupt_sent)["params"]
        assert interrupt_params == {"session_id": "s1", "execution_generation": 4}
        CanonicalInterruptParams.model_validate(interrupt_params)

        redirect_sent, redirect_reply = wire.to_gateway(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session.redirect",
            "params": {"session_id": "s1", "text": "change plan"},
        }))
        assert redirect_reply is None
        redirect_params = json.loads(redirect_sent)["params"]
        assert redirect_params == {"session_id": "s1", "text": "change plan", "execution_generation": 4}
        CanonicalCorrectionParams.model_validate(redirect_params)

        steer_sent, steer_reply = wire.to_gateway(json.dumps({
            "jsonrpc": "2.0", "id": 4, "method": "session.steer",
            "params": {"session_id": "s1", "text": "nudge"},
        }))
        assert steer_reply is None
        steer_params = json.loads(steer_sent)["params"]
        assert steer_params == {"session_id": "s1", "text": "nudge", "execution_generation": 4}
        CanonicalCorrectionParams.model_validate(steer_params)

    def test_canonical_control_frames_with_generation_pass_through_unchanged(self):
        wire = OldPromptWire()
        wire.to_client(json.dumps({
            "jsonrpc": "2.0", "id": 1,
            "result": {"session_id": "s1", "execution_generation": 9},
        }))
        for method, extra in (
            ("session.interrupt", {"hold_queue": True}),
            ("session.redirect", {"text": "now"}),
            ("session.steer", {"text": "later"}),
        ):
            frame = json.dumps({
                "jsonrpc": "2.0", "id": 5, "method": method,
                "params": {"session_id": "s1", "execution_generation": 8, **extra},
            })
            assert wire.to_gateway(frame) == (frame, None)


class _AuthorityPipeGateway:
    """In-process gateway socket adapter backed by a real ``AuthorityConnection``."""

    close_code = None
    close_reason = None

    def __init__(self, connection: AuthorityConnection) -> None:
        self._connection = connection
        self._outbox: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, data: str) -> None:
        req = json.loads(data)
        resp = await self._connection.dispatch(req)
        if resp is not None:
            await self._outbox.put(json.dumps(resp, ensure_ascii=False))

    def push_event(self, frame: dict) -> None:
        self._outbox.put_nowait(json.dumps(frame, ensure_ascii=False))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self._outbox.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._outbox.get()
        if item is None:
            raise StopAsyncIteration
        return item


class _ClientPipeWs:
    query_params: dict = {}

    def __init__(self) -> None:
        self._inbox: asyncio.Queue[dict] = asyncio.Queue()
        self.replies: asyncio.Queue[dict] = asyncio.Queue()

    def send_rpc(self, rid: int, method: str, params: dict) -> None:
        self._inbox.put_nowait({
            "type": "websocket.receive",
            "text": json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}),
        })

    def disconnect(self) -> None:
        self._inbox.put_nowait({"type": "websocket.disconnect", "code": 1000, "reason": ""})

    async def receive(self) -> dict:
        return await self._inbox.get()

    async def send_text(self, data: str) -> None:
        await self.replies.put(json.loads(data))

    async def send_bytes(self, data: bytes) -> None:
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass


@pytest.mark.asyncio
async def test_session_relay_pipe_admits_cn_desktop_resume_and_submit_on_real_authority(tmp_path):
    """End-to-end through ``SessionRelay._pipe`` into a real ``AuthorityConnection`` + SQLite store:
    CN Desktop ``session.resume`` (with ``since_seq``/``since_session_id``/``epoch``) and
    ``prompt.submit`` (with ``client_message_id``) succeed without ``4001 invalid_params``, persist
    the durable admission, and deduplicate retries carrying the same ``client_message_id``."""
    with open_persistence(profile_scope(home=tmp_path)) as db:
        seed_session(db, "s-cn", "test")
        epoch = db.runtime.begin_epoch(instance_id="inst")
        authority = SessionAuthority(
            SimpleNamespace(_draining=False),
            profile_id=str(tmp_path),
            instance_id="inst",
            epoch=epoch,
            persistence=db,
        )
        authority.sessions["s-cn"] = LiveSession(None, "route")
        connection = AuthorityConnection(authority, object(), {"user_id": "owner"})
        relay = relay_mod.SessionRelay(tmp_path)
        gw = _AuthorityPipeGateway(connection)
        ws = _ClientPipeWs()
        pipe_task = asyncio.create_task(relay._pipe(ws, gw))
        try:
            # 1. CN Desktop reconnect-style session.resume with P-100 replay fields.
            ws.send_rpc(1, "session.resume", {
                "session_id": "s-cn",
                "since_seq": 10,
                "since_session_id": "s-cn",
                "epoch": "old-epoch",
            })
            resume_resp = await asyncio.wait_for(ws.replies.get(), 5.0)
            assert "error" not in resume_resp, resume_resp
            snapshot = CANONICAL_METHODS["session.resume"].result.model_validate(resume_resp["result"])
            assert snapshot.session_id == "s-cn"

            # 2. CN Desktop prompt.submit carrying client_message_id (no submission_id/input_id).
            ws.send_rpc(2, "prompt.submit", {
                "session_id": "s-cn",
                "text": "ping external hermes",
                "client_message_id": "cm-cxv07-1",
            })
            submit_resp = await asyncio.wait_for(ws.replies.get(), 5.0)
            assert "error" not in submit_resp, submit_resp
            receipt = CANONICAL_METHODS["prompt.submit"].result.model_validate(submit_resp["result"]).root
            assert receipt.status in {"queued", "started"}
            stored = db.admissions.get(admission_id=receipt.admission_id)
            assert stored is not None
            assert stored.request_id == "cm-cxv07-1"
            assert stored.payload["text"] == "ping external hermes"

            # 3. Retrying with the same client_message_id deduplicates to the exact same admission.
            ws.send_rpc(3, "prompt.submit", {
                "session_id": "s-cn",
                "text": "ping external hermes",
                "client_message_id": "cm-cxv07-1",
            })
            retry_resp = await asyncio.wait_for(ws.replies.get(), 5.0)
            assert "error" not in retry_resp, retry_resp
            retry_receipt = CANONICAL_METHODS["prompt.submit"].result.model_validate(retry_resp["result"]).root
            assert retry_receipt.admission_id == receipt.admission_id

            # 4. Legacy session.redirect without execution_generation gets generation filled by relay
            #    (and is not rejected with 4001 invalid_params; idle session returns stale_generation).
            ws.send_rpc(4, "session.redirect", {
                "session_id": "s-cn",
                "text": "follow up",
            })
            redirect_resp = await asyncio.wait_for(ws.replies.get(), 5.0)
            if "error" in redirect_resp:
                assert redirect_resp["error"]["data"]["reason"] != "invalid_params", redirect_resp
        finally:
            ws.disconnect()
            await asyncio.wait_for(pipe_task, 5.0)
            await connection.close()


@pytest.mark.asyncio
async def test_canonical_model_options_supports_cn_slug_filter(tmp_path, monkeypatch):
    """``gateway/session_config.py::model_options`` accepts CN Desktop's ``slug_filter``,
    filtering canonical provider rows while preserving user-defined/custom rows, and still
    refuses malformed ``slug_filter`` types with ``4001 invalid_params``."""
    from hermes_cli import inventory

    fake_ctx = SimpleNamespace(
        current_provider="openai",
        with_overrides=lambda **kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(inventory, "load_picker_context", lambda: fake_ctx)
    monkeypatch.setattr(
        inventory,
        "build_model_options_payload",
        lambda ctx, **kwargs: {
            "providers": [
                {"slug": "openai", "name": "OpenAI", "models": ["gpt-5"]},
                {"slug": "anthropic", "name": "Anthropic", "models": ["claude"]},
                {"slug": "my-local-vllm", "name": "My Local", "models": ["qwen"], "is_user_defined": True},
            ],
            "model": "gpt-5",
            "provider": "openai",
        },
    )

    with open_persistence(profile_scope(home=tmp_path)) as db:
        epoch = db.runtime.begin_epoch(instance_id="inst")
        authority = SessionAuthority(
            SimpleNamespace(_draining=False),
            profile_id=str(tmp_path),
            instance_id="inst",
            epoch=epoch,
            persistence=db,
        )
        connection = AuthorityConnection(authority, object(), {"user_id": "owner"})
        try:
            resp = await connection.dispatch({
                "id": 1,
                "method": "model.options",
                "params": {"slug_filter": ["openai"]},
            })
            assert "error" not in resp, resp
            slugs = [row["slug"] for row in resp["result"]["providers"]]
            assert slugs == ["openai", "my-local-vllm"]

            bad = await connection.dispatch({
                "id": 2,
                "method": "model.options",
                "params": {"slug_filter": "openai"},
            })
            assert bad["error"]["code"] == 4001
            assert bad["error"]["data"]["reason"] == "invalid_params"
        finally:
            await connection.close()
