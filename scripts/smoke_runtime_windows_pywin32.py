"""[CN-fork] P-181: verify frozen Windows pywin32 modules, private-file ACLs, and host rendezvous.

PyInstaller's static analyzer misses dynamically imported pywin32 modules (``windows_ssh_runtime``
via ``importlib.import_module``) and C-level implicit imports such as ``win32timezone`` (loaded
inside ``win32file.GetFileInformationByHandle`` when constructing ``PyTime``). Exercise those
paths inside the real frozen Windows executable so a missing module blocks the release build.

Run via: ``<runtime.exe> __run-script scripts/smoke_runtime_windows_pywin32.py``.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_PYWIN32_MODULES = (
    "ntsecuritycon",
    "pywintypes",
    "win32api",
    "win32con",
    "win32event",
    "win32file",
    "win32gui",
    "win32job",
    "win32security",
    "win32timezone",
    "winerror",
)


def main() -> int:
    assert sys.platform == "win32" and getattr(sys, "frozen", False), (
        "Run this smoke test with the frozen Windows runtime"
    )
    # Strip checkout/scripts paths that __run-script adds so every import resolves from the bundle.
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() not in (ROOT, ROOT / "scripts")]

    for mod in REQUIRED_PYWIN32_MODULES:
        importlib.import_module(mod)
    print(f"Frozen pywin32 imports OK: {len(REQUIRED_PYWIN32_MODULES)} modules")

    with tempfile.TemporaryDirectory(prefix="hermes-win32-pywin32-smoke-") as tmp:
        # Resolve canonical long path so GetFinalPathNameByHandle never mismatches 8.3 short names.
        work = Path(tmp).resolve()
        hermes_home = work / "hermes-home"
        lock_dir = work / "gateway-locks"
        os.environ["HERMES_HOME"] = str(hermes_home)
        os.environ["HERMES_GATEWAY_LOCK_DIR"] = str(lock_dir)

        from gateway import host_rendezvous as hr
        from hermes_cli import windows_ssh_runtime as wsr
        from hermes_dir_acl import _grant_with_pywin32
        from tui_gateway.host_supervisor import append_log_record

        # 1. write_private_file triggers CreateFile -> GetFinalPathNameByHandle ->
        #    GetFileInformationByHandle (which imports win32timezone in C) -> _verify_security -> WriteFile.
        private_file = work / "private.token"
        wsr.write_private_file(private_file, b"first-secret-value")
        assert private_file.read_bytes() == b"first-secret-value"
        wsr.write_private_file(private_file, b"second-secret-value")
        assert private_file.read_bytes() == b"second-secret-value"

        # 2. desktop-ssh upload_token + read_token roundtrip (delete-on-close).
        ownership_id = "a" * 32
        spawn_nonce = "0123456789abcdef"
        ssh_token = "f" * 64
        uploaded = wsr.upload_token(ownership_id, spawn_nonce, ssh_token.encode("ascii"))
        token_file = Path(uploaded["path"])
        assert token_file.is_file()
        assert wsr.read_token(str(token_file)) == ssh_token
        assert not token_file.exists(), "read_token must delete the token file on close"

        # 3. hermes_dir_acl._grant_with_pywin32 exercises GetFileInformationByHandle + DACL update.
        acl_dir = work / "acl-dir"
        acl_dir.mkdir()
        grant_result = _grant_with_pywin32(acl_dir, is_dir=True, expected=os.path.realpath(acl_dir))
        assert isinstance(grant_result, bool)

        # 4. host_supervisor.append_log_record exercises FILE_APPEND_DATA via pywin32.
        log_file = work / "host.log"
        append_log_record(log_file, "win32-smoke-entry")
        assert log_file.read_text(encoding="utf-8-sig").strip() == "win32-smoke-entry"

        # 5. host_rendezvous.publish_record writes non-empty host-serve.token + valid host-serve.json.
        outcome, error = hr.claim_host_lock(hr.ROLE_SERVE)
        assert outcome is hr.HostLockOutcome.ACQUIRED, (outcome, error)
        try:
            serve_token = "frozen-win32-smoke-session-token"
            record = hr.publish_record(
                hr.ROLE_SERVE,
                host="127.0.0.1",
                port=9119,
                profiles=("default",),
                token=serve_token,
                home=str(hermes_home),
            )
            assert record is not None, "publish_record returned None in frozen Windows runtime"
            token_path = hr.token_path(hr.ROLE_SERVE)
            record_path = hr.record_path(hr.ROLE_SERVE)
            assert token_path.is_file() and token_path.stat().st_size > 0
            assert hr.read_token(hr.ROLE_SERVE) == serve_token
            parsed = json.loads(record_path.read_text(encoding="utf-8-sig"))
            assert parsed["role"] == hr.ROLE_SERVE and parsed["port"] == 9119
            live = hr.read_record(hr.ROLE_SERVE)
            assert live is not None and hr.record_token_is_consistent(live)
        finally:
            hr.clear_record(hr.ROLE_SERVE)
            hr.release_host_lock(hr.ROLE_SERVE)

    print("Frozen Windows pywin32, private-file ACL, and host_rendezvous smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
