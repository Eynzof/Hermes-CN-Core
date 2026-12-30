"""Loopback publisher for Skills Hub tests. Its keys and artifacts exist only for one test."""

import base64
import hashlib
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hermes_constants import get_hermes_home

ROOT = "/keys/v1/root.json"
SNAPSHOT = "/skills/v1/snapshot.json"
BLOBS = "/skills/v1/blobs/sha256/"
PREFIX = "HERMES_CN_SKILLS_REGISTRY_"


def wire(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def public(private):
    return base64.b64encode(private.public_key().public_bytes_raw()).decode()


def sign(doc, key):
    signature = base64.b64encode(key.sign(wire(doc))).decode()
    return wire({**doc, "signature": signature})


def iso(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest_hash(files):
    plan = [{k: item[k] for k in ("path", "sha256", "bytes")} for item in files]
    return digest(wire(sorted(plan, key=lambda f: f["path"])))


class Publisher:
    url: str

    def __init__(self):
        self.requests, self.responses, self.errors = [], {}, {}
        self.root_key = Ed25519PrivateKey.generate()
        self.key = Ed25519PrivateKey.generate()
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.root = {
            "schema": 1, "revision": 3, "key_id": "root-test", "issued_at": iso(self.now),
            "expires": iso(self.now + timedelta(days=365)),
            "delegations": {"skills": {"key_id": "skills-test", "public_key": public(self.key)},
                            "config": {"key_id": "config-test", "public_key": public(Ed25519PrivateKey.generate())}},
        }
        self.snapshot: dict = {
            "schema": 1, "revision": 4, "key_id": "skills-test", "issued_at": iso(self.now),
            "expires": iso(self.now + timedelta(days=7)), "root": "skills", "targets": {},
        }
        self.contents = {
            "references/说明.md": "测试".encode(),
            "SKILL.md": b"---\nname: sample\ndescription: Test skill.\n---\n\nA short guide.\n",
        }
        files = []
        for path, data in self.contents.items():
            self.responses[BLOBS + digest(data)] = data
            files.append({"path": path, "mode": "text", "sha256": digest(data), "bytes": len(data)})
        self.skill = {
            "identifier": "cn/sample", "name": "sample", "description": "Test skill.", "title_zh": "示例技能",
            "summary_zh": "整理资料", "category": "办公", "tags": ["文档"], "bundled": False,
            "version": "1.0.0", "license": "MIT", "content_hash": manifest_hash(files), "files": files,
        }
        self.index = {"schema": 1, "generated_at": iso(self.now), "entries": [self.skill]}
        self.revoked = {"schema": 1, "revision": 1, "entries": []}
        self.publish()

    def rule(self, action="disable", content_hash="*"):
        return {"identifier": self.skill["identifier"], "content_hash": content_hash,
                "action": action, "reason_zh": "已撤销", "issued_at": iso(self.now), "version": "1.0.0"}

    def publish(self):
        for name, doc in (("index", self.index), ("revoked", self.revoked)):
            # Deliberately non-canonical targets. The digest is over the original file.
            data = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()
            path = f"/skills/v1/{name}/{digest(data)}.json"
            self.responses[path] = data
            self.snapshot["targets"][name] = {"path": path, "bytes": len(data), "sha256": digest(data)}
        self.sign()

    def sign(self):
        self.responses[ROOT] = sign(self.root, self.root_key)
        self.responses[SNAPSHOT] = sign(self.snapshot, self.key)
        self.etag = '"' + digest(self.responses[SNAPSHOT]) + '"'

    def configure(self, home=None, **overrides):
        cfg = {"enabled": True, "url": self.url, "mirrors": [], "root_public_key": public(self.root_key)}
        cfg.update(overrides)
        home = home or get_hermes_home()
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(json.dumps({"skills": {"cn_registry": cfg, "disabled": ["existing"]}}))


@pytest.fixture
def registry(monkeypatch):
    publisher = Publisher()
    for option in ("ENABLED", "URL", "MIRRORS", "ROOT_KEY"):
        monkeypatch.delenv(PREFIX + option, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.removeprefix("/mirror")
            tag = self.headers.get("If-None-Match")
            publisher.requests.append((self.path, tag))
            if self.path in publisher.errors:
                self.send_response(publisher.errors[self.path])
                self.send_header("Location", "/redirected")
                self.end_headers()
                return
            if path == SNAPSHOT and tag == publisher.etag:
                self.send_response(304)
                self.end_headers()
                return
            if path not in publisher.responses:
                self.send_error(404)
                return
            data = publisher.responses[path]
            self.send_response(200)
            if path == SNAPSHOT:
                self.send_header("ETag", publisher.etag)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        publisher.url = f"http://127.0.0.1:{server.server_port}"
        publisher.configure()
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield publisher
        finally:
            server.shutdown()
            worker.join(5)
