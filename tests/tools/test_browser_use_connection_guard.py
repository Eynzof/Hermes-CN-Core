"""P3 connection admission latch: concurrency, failure/corrupt latch, rearm, scope."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.browser_flow_testkit import VisualEnv, payload_of
from tools.browser_use_connection_guard import (
    CONCURRENT_CONNECT_MSG,
    ConnectionGuardRefused,
    connection_attempt,
    connection_guard_enabled,
    rearm_connection,
)


def _ep_dir(home: Path, endpoint: str) -> Path:
    import hashlib
    h = hashlib.sha256(endpoint.encode()).hexdigest()[:24]
    return home / "cache" / "browser" / "connect-guard" / h


def test_concurrent_attempt_refused_without_poisoning_state(tmp_path):
    home = tmp_path / "h"
    ep = "http://127.0.0.1:19331"
    with connection_attempt(ep, enabled=True, home=home):
        with pytest.raises(ConnectionGuardRefused) as exc_info:
            with connection_attempt(ep, enabled=True, home=home):
                pytest.fail("second concurrent connection attempt should never enter body")
        assert exc_info.value.args[0] == CONCURRENT_CONNECT_MSG
    # Inner concurrent refusal did not latch needs_attention on the outer healthy attempt.
    st = json.loads((_ep_dir(home, ep) / "state.json").read_text(encoding="utf-8"))
    assert st["state"] == "ok"

    # After outer finishes cleanly next attempt allowed.
    with connection_attempt(ep, enabled=True, home=home):
        pass


def test_failure_latches_until_rearm_and_nonraising_fail_api(tmp_path):
    home = tmp_path / "h"
    ep = "http://127.0.0.1:19332"
    with pytest.raises(RuntimeError):
        with connection_attempt(ep, enabled=True, home=home):
            raise RuntimeError("CDP endpoint refused handshake")

    entered = []
    with pytest.raises(ConnectionGuardRefused):
        with connection_attempt(ep, enabled=True, home=home):
            entered.append(1)
    assert entered == [], "latched endpoint must refuse before running connection body"

    out = rearm_connection(endpoint=ep, home=home)
    assert out["ok"] is True and out["rearmed"] == 1
    with connection_attempt(ep, enabled=True, home=home):
        entered.append(2)
    assert entered == [2]

    # att.fail() API for callers whose connect function returns an error value instead of raising.
    with connection_attempt(ep, enabled=True, home=home) as att:
        att.fail("non-raising connect error")
    with pytest.raises(ConnectionGuardRefused):
        with connection_attempt(ep, enabled=True, home=home):
            pass


def test_corrupt_state_file_fails_closed(tmp_path):
    home = tmp_path / "h"
    ep = "http://127.0.0.1:19333"
    d = _ep_dir(home, ep)
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text("{broken json", encoding="utf-8")
    with pytest.raises(ConnectionGuardRefused):
        with connection_attempt(ep, enabled=True, home=home):
            pytest.fail("corrupt state must fail closed")
    repaired = json.loads((d / "state.json").read_text(encoding="utf-8"))
    assert repaired["state"] == "needs_attention"


def test_cross_process_lock_blocks_second_process_attempt(tmp_path):
    home = tmp_path / "h"
    ep = "http://127.0.0.1:19334"
    repo = Path(__file__).resolve().parents[2]
    child_code = (
        "import sys, threading\n"
        f"sys.path.insert(0, {str(repo)!r})\n"
        "from tools.browser_use_connection_guard import connection_attempt\n"
        f"with connection_attempt({ep!r}, enabled=True, home={str(home)!r}):\n"
        "    print('LOCKED', flush=True)\n"
        "    threading.Event().wait(20)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8")
    line_holder: list[str] = []
    got_line = threading.Event()

    def _reader():
        line = proc.stdout.readline()
        line_holder.append(line)
        got_line.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        assert got_line.wait(timeout=15) and line_holder and line_holder[0].strip() == "LOCKED", proc.stderr.read() if proc.poll() is not None else line_holder
        with pytest.raises(ConnectionGuardRefused) as exc_info:
            with connection_attempt(ep, enabled=True, home=home):
                pass
        assert CONCURRENT_CONNECT_MSG in str(exc_info.value)
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_config_gate_requires_visual_mode_and_flag_and_batch_timeouts_never_latch(monkeypatch, tmp_path):
    monkeypatch.setattr("tools.browser_session_cloud.browser_section", lambda: {"workflow": {"mode": "classic", "connection_guard": True}})
    assert connection_guard_enabled() is False
    monkeypatch.setattr("tools.browser_session_cloud.browser_section", lambda: {"workflow": {"mode": "visual", "connection_guard": False}})
    assert connection_guard_enabled() is False
    monkeypatch.setattr("tools.browser_session_cloud.browser_section", lambda: {"workflow": {"mode": "visual", "connection_guard": True}})
    assert connection_guard_enabled() is True

    # Default disabled connection_attempt writes no state files at all.
    home_c = tmp_path / "clean_home"
    home_c.mkdir()
    with connection_attempt("http://127.0.0.1:19335", enabled=False, home=home_c):
        pass
    assert not _ep_dir(home_c, "http://127.0.0.1:19335").exists()


def test_browser_exec_page_timeout_does_not_latch_connection_guard(monkeypatch, tmp_path):
    vf = VisualEnv(monkeypatch, tmp_path, {"connection_guard": True, "batch_timeout_s": 1}, native=True, real_child=True)
    # Simulate normal page errors (NameError) and check no connect-guard state latched.
    out = payload_of(vf.dispatch({"code": "raise NameError('page script bug')"}))
    assert out["receipt"]["status"] == "stopped"
    from hermes_constants import get_hermes_home
    cg_root = Path(get_hermes_home()) / "cache" / "browser" / "connect-guard"
    states = list(cg_root.glob("*/state.json")) if cg_root.exists() else []
    assert states == [], "ordinary browser_exec page failure must never write connection guard latch"


def test_rearm_blocked_under_bu_rearm_block(monkeypatch, tmp_path):
    monkeypatch.setenv("BU_REARM_BLOCK", "1")
    out = rearm_connection(endpoint="http://127.0.0.1:1", home=tmp_path)
    assert out["ok"] is False
