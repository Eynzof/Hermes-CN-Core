"""[CN-fork] Desktop #168: Feishu classifies webhook port conflicts for the Desktop takeover prompt.

Migrated from the fork's ``tests/gateway/test_gateway_conflict.py`` (the ``feishu._classify_address_in_use``
cases) and checks the lazy-SDK behaviour the fork's ``tests/gateway/test_feishu_lazy_import.py`` covered,
which the official plugin already provides.
"""
from __future__ import annotations

import asyncio
import errno
import sys
import types

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


def _feishu():
    return load_mirror_plugin("feishu", "adapter")


def _fake_status(monkeypatch, detail):
    calls = []
    module = types.ModuleType("gateway.status")

    def classify_port_conflict(port):
        calls.append(port)
        return dict(detail, port=port)

    module.classify_port_conflict = classify_port_conflict
    monkeypatch.setitem(sys.modules, "gateway.status", module)
    return calls


def test_classify_address_in_use_detects_wrapped_eaddrinuse(monkeypatch):
    feishu = _feishu()
    calls = _fake_status(monkeypatch, {"kind": "port", "can_takeover": True, "owner_pid": 42})
    wrapped = RuntimeError("bind failed")
    wrapped.__cause__ = OSError(errno.EADDRINUSE, "Address already in use")
    assert feishu._classify_address_in_use(wrapped, 8765) == {"kind": "port", "can_takeover": True, "owner_pid": 42, "port": 8765}
    assert calls == [8765]


def test_classify_address_in_use_windows_codes(monkeypatch):
    feishu = _feishu()
    _fake_status(monkeypatch, {"kind": "port", "can_takeover": False})
    win = OSError(10048, "Only one usage of each socket address")
    assert feishu._classify_address_in_use(win, 8765)["kind"] == "port"
    by_winerror = OSError("bind")
    by_winerror.winerror = 10048
    outer = RuntimeError("wrapped")
    outer.__context__ = by_winerror
    assert feishu._classify_address_in_use(outer, 9000)["port"] == 9000


def test_classify_address_in_use_ignores_other_errors(monkeypatch):
    feishu = _feishu()
    calls = _fake_status(monkeypatch, {"kind": "port"})
    assert feishu._classify_address_in_use(OSError(errno.ECONNREFUSED, "refused"), 8765) is None
    assert feishu._classify_address_in_use(RuntimeError("other"), 8765) is None
    assert calls == []


def test_classify_address_in_use_without_core_helper(monkeypatch):
    feishu = _feishu()
    monkeypatch.setitem(sys.modules, "gateway.status", types.ModuleType("gateway.status"))  # no classify_port_conflict
    detail = feishu._classify_address_in_use(OSError(errno.EADDRINUSE, "in use"), 8765)
    assert detail == {"kind": "port", "port": 8765, "can_takeover": False, "owner_pid": None, "owner_home": None}


def test_connect_reports_port_conflict_as_gateway_conflict_port(monkeypatch):
    feishu = _feishu()
    _fake_status(monkeypatch, {"kind": "port", "can_takeover": False})
    adapter = object.__new__(feishu.FeishuAdapter)
    adapter._app_id, adapter._app_secret = "cli_test", "test-only"
    adapter._connection_mode, adapter._verification_token, adapter._encrypt_key = "webhook", "tok", ""
    adapter._webhook_port = 8765
    fatal = []

    async def _noop(*a, **k):
        return None

    async def _bind_fails():
        raise RuntimeError("cannot bind") from OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(feishu, "_load_lark_oapi", lambda: True)
    monkeypatch.setattr(feishu, "acquire_scoped_lock", lambda *a, **k: (True, None))
    monkeypatch.setattr(feishu.FeishuAdapter, "platform", types.SimpleNamespace(value="feishu"), raising=False)
    adapter._connect_with_retry = _bind_fails
    adapter._release_app_lock = _noop
    adapter._set_fatal_error = lambda code, message, *, retryable, error_detail=None: fatal.append(
        (code, retryable, error_detail))
    assert asyncio.run(adapter.connect()) is False
    assert fatal == [("gateway_conflict_port", True, {"kind": "port", "can_takeover": False, "port": 8765})]


def test_fatal_error_detail_falls_back_on_cores_without_it():
    feishu = _feishu()
    adapter = object.__new__(feishu.FeishuAdapter)
    seen = []
    adapter._set_fatal_error = lambda code, message, *, retryable: seen.append((code, retryable))
    adapter._cn_set_fatal_error("feishu_app_lock", "busy", retryable=False, error_detail={"kind": "app_lock"})
    assert seen == [("feishu_app_lock", False)]


def test_sdk_stays_unimported_until_connect_and_builders_fall_back(monkeypatch):
    """Official equivalent of the fork's lazy-import tests: no lark_oapi import at module load, and the
    request builders return plain objects while the SDK is unbound (adapter.py:_sdk_build)."""
    feishu = _feishu()
    assert feishu.lark is None or "lark_oapi" in sys.modules
    monkeypatch.setattr(feishu, "CreateMessageRequestBody", None)
    monkeypatch.setattr(feishu, "CreateMessageRequest", None)
    body = feishu.FeishuAdapter._build_create_message_body(
        receive_id="oc_chat", msg_type="text", content='{"text":"hello"}', uuid_value="uuid-1")
    request = feishu.FeishuAdapter._build_create_message_request("chat_id", body)
    assert (body.receive_id, body.uuid) == ("oc_chat", "uuid-1")
    assert request.receive_id_type == "chat_id" and request.request_body is body


def test_loading_the_plugin_does_not_import_the_qr_library():
    """P-121: qrcode pulls in PIL, whose native libraries made the first launch after an install overrun the plugin
    load deadline, so the channel was missing until the next launch."""
    import subprocess
    from tests.cn_plugin_mirror.conftest import ROOT

    code = ("import sys; import hermes_bootstrap; from tests.cn_plugin_mirror.conftest import load_mirror_plugin as load\n"
            "adapter = load('feishu', 'adapter'); load('feishu', 'register')\n"
            "print(sorted(m for m in ('qrcode', 'PIL', 'lark_oapi') if m in sys.modules))\n"
            "print(adapter._render_qr('https://example.com'))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, encoding="utf-8", check=False)
    lines = done.stdout.splitlines()
    assert lines and lines[0] == "[]", done.stdout + done.stderr
    assert lines[-1] == "True", done.stdout + done.stderr


def test_disconnect_releases_resources_when_ws_teardown_raises():
    """[CN-fork] P-134 (#266): the release half of ``disconnect()`` runs in ``finally``."""
    from unittest.mock import AsyncMock, Mock

    feishu = _feishu()
    adapter = object.__new__(feishu.FeishuAdapter)
    adapter._running = True
    adapter._ws_supervisor = None
    adapter._ws_client = None
    adapter._ws_thread_loop = None
    adapter._pending_text_batch_tasks = {}
    adapter._pending_media_batch_tasks = {}
    for name in ("_cancel_ws_stuck_timer", "_reset_batch_buffers", "_disable_websocket_auto_reconnect",
                 "_shutdown_sdk_executor", "_persist_seen_message_ids", "_mark_disconnected"):
        setattr(adapter, name, Mock())
    for name in ("_cancel_pending_tasks", "_stop_webhook_server", "_release_app_lock"):
        setattr(adapter, name, AsyncMock(return_value=None))
    adapter._teardown_ws_thread = AsyncMock(side_effect=RuntimeError("ws wedge"))

    try:
        asyncio.run(adapter.disconnect())
    except RuntimeError as exc:
        assert str(exc) == "ws wedge"
    else:
        raise AssertionError("the teardown error must still propagate")

    adapter._shutdown_sdk_executor.assert_called_once()
    adapter._persist_seen_message_ids.assert_called_once()
    adapter._release_app_lock.assert_awaited_once()
    adapter._mark_disconnected.assert_called_once()

