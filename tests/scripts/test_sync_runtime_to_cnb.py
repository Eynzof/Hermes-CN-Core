"""Behavior-contract tests for scripts/sync_runtime_to_cnb.py."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from scripts.sync_runtime_to_cnb import SyncOptions, parse_args, sync_runtime_to_cnb, validate_options


def _start_fake_cnb_server(existing_release: dict | None = None):
    state: dict = {
        "existing_release": existing_release,
        "requests": [],
        "uploaded_bytes": {},
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            state["requests"].append(("GET", self.path, dict(self.headers)))
            if "/-/releases/tags/" in self.path:
                if state["existing_release"] is not None:
                    self._send_json(200, state["existing_release"])
                else:
                    self._send_json(404, {"error": "not found"})
                return
            self._send_json(404, {"error": "unexpected GET"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            state["requests"].append(("POST", self.path, dict(self.headers), raw))
            base = f"http://127.0.0.1:{self.server.server_port}"
            if self.path.endswith("/-/releases"):
                self._send_json(201, {"id": "rel-42", "assets": []})
                return
            if self.path.endswith("/asset-upload-url"):
                body = json.loads(raw.decode("utf-8"))
                name = body["asset_name"]
                self._send_json(
                    201,
                    {
                        "upload_url": f"{base}/cos-upload/{name}",
                        "verify_url": f"{base}/verify/{name}",
                    },
                )
                return
            if self.path.startswith("/verify/"):
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "unexpected POST"})

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            state["requests"].append(("PUT", self.path, dict(self.headers)))
            assert "Authorization" not in self.headers, "PUT to COS must not send Authorization"
            name = self.path.rsplit("/", 1)[-1]
            state["uploaded_bytes"][name] = raw
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:
            state["requests"].append(("HEAD", self.path, dict(self.headers)))
            name = self.path.rsplit("/", 1)[-1]
            data = state["uploaded_bytes"].get(name)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


def test_sync_creates_release_streams_upload_without_auth_and_verifies_head(tmp_path: Path) -> None:
    archive = tmp_path / "hermes-agent-cn-runtime-darwin-arm64.zip"
    payload = b"signed-runtime-zip-payload"
    archive.write_bytes(payload)
    manifest = tmp_path / "stable-darwin-arm64.json"
    manifest.write_text('{"schemaVersion":2}\n', encoding="utf-8")

    server, state = _start_fake_cnb_server(existing_release=None)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        opts = SyncOptions(
            cnb_repo="hermesagent-cn/Hermes-CN-Core",
            tag="runtime-v1.0.3-cn.16",
            cnb_api_base=base,
            cnb_web_base=base,
            assets_dir=str(tmp_path),
            ttl=30,
            allow_http_for_test=True,
        )
        result = sync_runtime_to_cnb(opts, "secret-token")
    finally:
        server.shutdown()
        server.server_close()

    assert result["releaseId"] == "rel-42"
    assert result["skipped"] == []
    assert [item["assetName"] for item in result["uploaded"]] == [
        "hermes-agent-cn-runtime-darwin-arm64.zip",
        "stable-darwin-arm64.json",
    ]
    assert result["uploaded"][0]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert state["uploaded_bytes"]["hermes-agent-cn-runtime-darwin-arm64.zip"] == payload
    verify_paths = [req[1] for req in state["requests"] if req[0] == "POST" and req[1].startswith("/verify/")]
    assert all("ttl=30" in p for p in verify_paths)


def test_sync_skips_existing_assets_unless_overwrite(tmp_path: Path) -> None:
    (tmp_path / "hermes-agent-cn-runtime-darwin-arm64.zip").write_bytes(b"already-present")
    (tmp_path / "stable-darwin-arm64.json").write_text('{"new":true}\n', encoding="utf-8")

    server, _ = _start_fake_cnb_server(
        existing_release={
            "id": "rel-existing",
            "assets": [{"name": "hermes-agent-cn-runtime-darwin-arm64.zip"}],
        }
    )
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        opts = SyncOptions(
            cnb_repo="hermesagent-cn/Hermes-CN-Core",
            tag="runtime-v1.0.3-cn.16",
            cnb_api_base=base,
            cnb_web_base=base,
            assets_dir=str(tmp_path),
            allow_http_for_test=True,
        )
        result = sync_runtime_to_cnb(opts, "secret-token")
    finally:
        server.shutdown()
        server.server_close()

    assert result["skipped"] == ["hermes-agent-cn-runtime-darwin-arm64.zip"]
    assert [item["assetName"] for item in result["uploaded"]] == ["stable-darwin-arm64.json"]


def test_validate_options_rejects_bad_repo_tag_ttl_and_http() -> None:
    base = parse_args(
        [
            "--cnb-repo",
            "hermesagent-cn/Hermes-CN-Core",
            "--tag",
            "runtime-v1.0.3-cn.16",
            "--assets-dir",
            "/tmp",
        ]
    )
    validate_options(base, "tok")
    with pytest.raises(ValueError, match="CNB_RELEASE_TOKEN"):
        validate_options(base, "")
    with pytest.raises(ValueError, match="Invalid CNB repo"):
        validate_options(SyncOptions(**{**base.__dict__, "cnb_repo": "../evil"}), "tok")
    with pytest.raises(ValueError, match="Invalid runtime release tag"):
        validate_options(SyncOptions(**{**base.__dict__, "tag": "v1.0.8"}), "tok")
    with pytest.raises(ValueError, match="ttl"):
        validate_options(SyncOptions(**{**base.__dict__, "ttl": 181}), "tok")
    with pytest.raises(ValueError, match="HTTPS"):
        validate_options(
            SyncOptions(**{**base.__dict__, "cnb_api_base": "http://api.cnb.cool"}), "tok"
        )
