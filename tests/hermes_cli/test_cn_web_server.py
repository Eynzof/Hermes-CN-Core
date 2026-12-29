"""[CN-fork] 从 tests/hermes_cli/test_web_server.py 迁出的 fork 独有 Desktop REST 回归测试。

合并官方 v0.23.6 时，官方把 web_server 的路由拆进 hermes_cli/web_routers/*（媒体在
web_routers/files.py，配置在 web_routers/config*.py，记忆后端在 web_routers/memory*.py）。
这里的用例保留 fork 行为（来源提交见各类注释），对应源码已移植到 web_routers 侧：媒体在
web_routers/cn_media.py，配置在 web_server_config.py，记忆后端路由在 web_routers/memory_providers.py。
"""

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest
import hermes_yaml as yaml

from hermes_cli.config import (
    reload_env,
    redact_key,
    OPTIONAL_ENV_VARS,
    DEFAULT_CONFIG,
)



def _create_test_directory_link(link: Path, target: Path) -> None:
    """Create a symlink, or a Windows junction when symlinks need elevation."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except (NotImplementedError, OSError) as symlink_error:
        if os.name != "nt":
            pytest.skip(f"directory symlinks unavailable: {symlink_error}")

    result = subprocess.run(
        [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/c",
            "mklink",
            "/J",
            str(link),
            str(target),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        pytest.skip(f"directory links unavailable: {result.stderr.strip()}")


def _remove_test_directory_link(link: Path) -> None:
    """Remove a directory link itself without traversing its target."""
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        link.rmdir()


@pytest.fixture
def _media_delivery_base(tmp_path, monkeypatch):
    """Import the delivery policy with a stable, isolated platform home."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    from gateway.platforms import base

    return base


class TestCnWebServerEndpoints:
    """[CN-fork] fork 独有用例（原 TestWebServerEndpoints；来源提交 220aa5e3cd, 631c182861, 64109b4e2c）。"""

    @pytest.fixture(autouse=True)
    def _setup_test_client(self, monkeypatch, _isolate_hermes_home):
        """Create a TestClient; the state DB lives under the test HERMES_HOME (官方 v0.23.6 写法)."""
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")

        from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

        self.client = TestClient(app)
        self.client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    @pytest.fixture(autouse=True)
    def _isolate_honcho_config(self):
        # Honcho tests write the suite-wide HERMES_HOME honcho.json; snapshot and
        # restore it so provider status/config state never leaks across tests.
        from hermes_constants import get_hermes_home

        path = get_hermes_home() / "honcho.json"
        before = path.read_bytes() if path.exists() else None
        yield
        if before is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(before)

    def test_put_memory_provider_config_can_save_without_activation(self, monkeypatch):
        from hermes_cli.config import load_config, save_config
        from hermes_cli.web_routers import memory_providers

        # v0.23.6 no longer bundles hindsight (it ships from the plugin mirror); stub the provider so
        # this keeps covering the core route's P-055 ``activate: false`` contract.
        saved = []
        monkeypatch.setattr(memory_providers, "_load_memory_provider", lambda name: object())
        monkeypatch.setattr(memory_providers, "_write_memory_provider_config_values",
                            lambda name, provider, values: saved.append((name, dict(values))))
        monkeypatch.setattr(memory_providers, "_require_memory_provider_ready", lambda name: None)

        config = load_config()
        config.setdefault("memory", {})["provider"] = ""
        save_config(config)

        resp = self.client.put(
            "/api/memory/providers/hindsight/config",
            json={
                "values": {
                    "mode": "local_external",
                    "api_url": "http://localhost:8888",
                    "bank_id": "hermes",
                    "recall_budget": "mid",
                },
                "activate": False,
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "active": ""}
        assert load_config()["memory"]["provider"] == ""

        resp = self.client.put(
            "/api/memory/providers/hindsight/config",
            json={
                "values": {
                    "mode": "local_external",
                    "api_url": "http://localhost:8888",
                    "bank_id": "hermes",
                    "recall_budget": "mid",
                }
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "active": "hindsight"}
        assert load_config()["memory"]["provider"] == "hindsight"

    @pytest.mark.skip(reason="[CN-fork] P-055: v0.23.6 no longer bundles openviking; its readiness rules "
                             "live with the plugin in the plugin mirror and are tested there")
    def test_saved_openviking_endpoint_becomes_ready_without_activation(self, monkeypatch):
        monkeypatch.delenv("OPENVIKING_ENDPOINT", raising=False)

        resp = self.client.put(
            "/api/memory/providers/openviking/config",
            json={
                "values": {
                    "endpoint": "http://127.0.0.1:1933",
                    "account": "default",
                    "user": "default",
                    "agent": "hermes",
                },
                "activate": False,
            },
        )

        assert resp.status_code == 200
        providers = {
            row["name"]: row
            for row in self.client.get("/api/memory").json()["providers"]
        }
        assert providers["openviking"]["status"] == "ready"

    def test_get_memory_provider_runtime_status_wraps_provider_snapshot(self, monkeypatch):
        from hermes_cli import web_server
        from hermes_cli.config import load_config, save_config

        class StubProvider:
            def get_runtime_status(self):
                return {
                    "configured": True,
                    "reachable": True,
                    "healthy": True,
                    "endpoint": "http://127.0.0.1:1933",
                    "console_url": "http://127.0.0.1:1933/studio",
                    "version": "0.3.26",
                    "error": "",
                    "details": {"kind": "openviking", "memory_stats": {"total_memories": 4}},
                }

        config = load_config()
        config.setdefault("memory", {})["provider"] = "openviking"
        save_config(config)
        from hermes_cli.web_routers import memory_providers  # v0.23.6: memory routes moved here
        monkeypatch.setattr(memory_providers, "_load_memory_provider", lambda name: StubProvider())

        resp = self.client.get("/api/memory/providers/openviking/status")

        assert resp.status_code == 200
        data = resp.json()
        assert data["provider"] == "openviking"
        assert data["active"] is True
        assert data["healthy"] is True
        assert data["details"]["kind"] == "openviking"
        assert data["checked_at"].endswith("Z")

    def test_get_unknown_memory_provider_runtime_status_returns_404(self):
        resp = self.client.get("/api/memory/providers/nope/status")

        assert resp.status_code == 404

    @pytest.mark.parametrize(
        ("extension", "mime_type"),
        [
            (".mp4", "video/mp4"),
            (".webm", "video/webm"),
            (".mov", "video/quicktime"),
            (".mkv", "video/x-matroska"),
            (".avi", "video/x-msvideo"),
            (".m4v", "video/x-m4v"),
            (".mpeg", "video/mpeg"),
            (".mpg", "video/mpeg"),
            (".ogv", "video/ogg"),
        ],
    )
    def test_get_media_serves_common_video_formats(self, extension, mime_type):
        """Common video files under a media root are returned as data URLs."""
        from hermes_constants import get_hermes_home

        cache_dir = get_hermes_home() / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        video = cache_dir / f"clip{extension}"
        video.write_bytes(b"video payload")

        resp = self.client.get("/api/media", params={"path": str(video)})
        assert resp.status_code == 200
        assert resp.json()["data_url"].startswith(f"data:{mime_type};base64,")

    def test_get_media_selects_upload_home_and_rejects_traversal(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(home))
        work = home / "profiles" / "work"
        for root in (home, work):
            folder = root / "uploads" / "thread"
            folder.mkdir(parents=True)
            (root / "config.yaml").write_text("{}", encoding="utf-8")
            (folder / "photo.png").write_bytes(b"png")

        def read(root, profile=None, path="uploads/thread/photo.png"):
            params = {"path": str(root / path)}
            if profile:
                params["profile"] = profile
            return self.client.get("/api/media", params=params)

        assert read(home).json()["data_url"] == "data:image/png;base64,cG5n"
        assert read(work, "work").status_code == 200
        assert read(work).status_code == read(home, "work").status_code == 403
        assert read(work, "../work").status_code == 400
        assert read(work, "missing").status_code == 404
        assert read(work, "work", "uploads/thread/../thread/photo.png").status_code in (400, 403)
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        assert read(work).status_code == read(home, "work").status_code == 403

    def test_media_file_streams_only_the_selected_upload_profile(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        work = home / "profiles" / "alpha"
        for root in (home, work):
            (root / "uploads").mkdir(parents=True)
            (root / "config.yaml").write_text("{}", encoding="utf-8")
            (root / "uploads" / "clip.mp4").write_bytes(root.name.encode())
        url = "/api/media/file"
        path = str(work / "uploads" / "clip.mp4")
        assert self.client.get(url, params={"path": path}).status_code == 403
        params = {"path": path, "profile": "alpha"}
        assert self.client.get("/api/media", params=params).status_code == 200
        response = self.client.get(url, params=params, headers={"Range": "bytes=1-3"})
        assert response.status_code == 206
        assert response.content == b"lph"
        assert self.client.get(url, params={"path": str(home / "uploads" / "clip.mp4"),
                                            "profile": "alpha"}).status_code == 403

    @pytest.mark.platforms("macos", "windows")
    @pytest.mark.parametrize("url, filename", [("/api/media", "a.png"), ("/api/media/file", "clip.mp4")])
    def test_desktop_media_refuses_case_variant_before_existence_check(
        self, tmp_path, monkeypatch, _media_delivery_base, url, filename
    ):
        home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        directory = home / "profiles" / "alpha" / "uploads"
        directory.mkdir(parents=True)
        (directory / filename).write_bytes(b"private")
        alias = tmp_path / ".HERMES" / "profiles" / "alpha" / "uploads"
        for target in (alias / filename, alias / ("missing-" + filename)):
            assert self.client.get(url, params={"path": str(target)}).status_code == 403

    @pytest.mark.platforms("macos")
    def test_desktop_media_refuses_equivalent_unicode_install_root(
        self, tmp_path, monkeypatch, _media_delivery_base
    ):
        home = tmp_path / "caf\u00e9"
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        directory = home / "profiles" / "alpha" / "uploads"
        directory.mkdir(parents=True)
        (directory / "a.png").write_bytes(b"private")
        alias = tmp_path / "cafe\u0301" / "profiles" / "alpha" / "uploads" / "a.png"
        if not alias.exists():
            pytest.skip("volume distinguishes composed and decomposed filenames")
        assert self.client.get("/api/media", params={"path": str(alias)}).status_code == 403

    @pytest.mark.parametrize("error", [False, True])
    def test_desktop_media_checks_external_ancestor_identity_and_fails_closed(
        self, tmp_path, monkeypatch, _media_delivery_base, error
    ):
        from hermes_cli.web_routers import cn_media

        home = tmp_path / "other-install"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        install = tmp_path / "default-install"
        install.mkdir()
        monkeypatch.setattr(cn_media, "get_default_hermes_root", lambda: install)
        alias = tmp_path / "volume-alias"
        directory = alias / "nested"
        directory.mkdir(parents=True)
        image = directory / "a.png"
        image.write_bytes(b"private")
        samefile = os.path.samefile

        def compare(left, right):
            if Path(left) == alias and Path(right) == install:
                if error:
                    raise PermissionError("cannot check volume")
                return True
            return samefile(left, right)

        monkeypatch.setattr(os.path, "samefile", compare)
        assert self.client.get("/api/media", params={"path": str(image)}).status_code == 403

    @pytest.mark.parametrize("redirect", ["profiles", "profiles/work", "profiles/work/uploads",
                                          "profiles/work/uploads/thread"])
    def test_media_profile_redirect_is_never_followed(self, monkeypatch, tmp_path, redirect):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(home))
        link = home / redirect
        link.parent.mkdir(parents=True)
        destination = tmp_path / "elsewhere"
        destination.mkdir()
        _create_test_directory_link(link, destination)
        try:
            work = home / "profiles" / "work"
            folder = work / "uploads" / "thread"
            folder.mkdir(parents=True, exist_ok=True)
            (work / "config.yaml").write_text("{}", encoding="utf-8")
            image = folder / "photo.png"
            image.write_bytes(b"private")
            response = self.client.get("/api/media", params={"path": str(image), "profile": "work"})
            assert response.status_code == 403
        finally:
            _remove_test_directory_link(link)

    def test_get_media_serves_safe_video_outside_roots_in_default_mode(
        self, tmp_path, monkeypatch, _media_delivery_base
    ):
        """A normal Desktop-style path follows the default delivery policy."""
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        monkeypatch.delenv("HERMES_MEDIA_DELIVERY_STRICT", raising=False)
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        outside = desktop / "clip.mp4"
        outside.write_bytes(b"video payload")

        resp = self.client.get("/api/media", params={"path": str(outside)})
        assert resp.status_code == 200
        assert resp.json()["data_url"].startswith("data:video/mp4;base64,")

    @pytest.mark.parametrize("target_exists", [False, True])
    def test_get_media_rejects_external_directory_link_before_resolve(
        self, target_exists, tmp_path, monkeypatch, _media_delivery_base
    ):
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        monkeypatch.delenv("HERMES_MEDIA_DELIVERY_STRICT", raising=False)
        real_dir = tmp_path / "real-desktop-media"
        real_dir.mkdir()
        video = real_dir / "linked.mp4"
        if target_exists:
            video.write_bytes(b"video payload")
        linked_dir = tmp_path / "linked-desktop-media"
        _create_test_directory_link(linked_dir, real_dir)

        try:
            resp = self.client.get(
                "/api/media",
                params={"path": str(linked_dir / video.name)},
            )
            assert resp.status_code == 403
        finally:
            _remove_test_directory_link(linked_dir)

    def test_get_media_rejects_path_blocked_by_delivery_policy(
        self, tmp_path, monkeypatch, _media_delivery_base
    ):
        """An allowed extension does not bypass the shared path validator."""
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        monkeypatch.delenv("HERMES_MEDIA_DELIVERY_STRICT", raising=False)
        blocked_dir = tmp_path / "blocked"
        blocked_dir.mkdir()
        outside = blocked_dir / "secret.mp4"
        outside.write_bytes(b"video payload")
        monkeypatch.setattr(
            _media_delivery_base,
            "_MEDIA_DELIVERY_DENIED_PREFIXES",
            (str(blocked_dir),),
        )

        resp = self.client.get("/api/media", params={"path": str(outside)})
        assert resp.status_code == 403

    def test_get_media_rejects_external_path_outside_desktop_mode(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("HERMES_DESKTOP", raising=False)
        video = tmp_path / "external.mp4"
        video.write_bytes(b"video payload")

        resp = self.client.get("/api/media", params={"path": str(video)})
        assert resp.status_code == 403

    @pytest.mark.parametrize("exists", [False, True])
    def test_get_media_external_rejection_does_not_reveal_existence(
        self, exists, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("HERMES_DESKTOP", raising=False)
        video = tmp_path / "external-probe.mp4"
        if exists:
            video.write_bytes(b"video payload")

        resp = self.client.get("/api/media", params={"path": str(video)})
        assert resp.status_code == 403

    @pytest.mark.parametrize(
        "path",
        [
            r"\\server\share\clip.mp4",
            r"\\?\C:\Windows\clip.mp4",
            r"\??\C:\Windows\clip.mp4",
        ],
    )
    def test_get_media_rejects_network_and_device_paths_before_access(self, path):
        resp = self.client.get("/api/media", params={"path": path})
        assert resp.status_code == 400

    @pytest.mark.parametrize("use_canonical_path", [False, True])
    @pytest.mark.parametrize("endpoint", ["/api/media", "/api/media/file"])
    def test_get_media_allows_symlinked_hermes_home(
        self, endpoint, use_canonical_path, tmp_path, monkeypatch
    ):
        real_home = tmp_path / "real-hermes-home"
        real_home.mkdir()
        linked_home = tmp_path / "linked-hermes-home"
        _create_test_directory_link(linked_home, real_home)

        try:
            monkeypatch.setenv("HERMES_HOME", str(linked_home))
            cache_dir = real_home / "cache"
            cache_dir.mkdir()
            video = cache_dir / "linked-home.mp4"
            video.write_bytes(b"video payload")
            requested = (
                video if use_canonical_path else linked_home / "cache" / video.name
            )

            resp = self.client.get(endpoint, params={"path": str(requested)})
            assert resp.status_code == 200
            if endpoint == "/api/media":
                assert resp.json()["data_url"].startswith("data:video/mp4;base64,")
            else:
                assert resp.content == b"video payload"
        finally:
            _remove_test_directory_link(linked_home)

    @pytest.mark.parametrize("target_exists", [False, True])
    def test_get_media_rejects_link_inside_media_root_before_resolve(
        self, target_exists, tmp_path
    ):
        from hermes_constants import get_hermes_home

        cache_dir = get_hermes_home() / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        outside = tmp_path / "outside-media-root"
        outside.mkdir()
        if target_exists:
            (outside / "secret.mp4").write_bytes(b"sensitive payload")
        redirect = cache_dir / "redirect"
        _create_test_directory_link(redirect, outside)

        try:
            resp = self.client.get(
                "/api/media",
                params={"path": str(redirect / "secret.mp4")},
            )
            assert resp.status_code == 403
        finally:
            _remove_test_directory_link(redirect)

    def test_media_link_check_rejects_windows_reparse_points(
        self, tmp_path, monkeypatch
    ):
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        fake_stat = SimpleNamespace(
            st_mode=web_server.stat.S_IFDIR,
            st_file_attributes=0x400,
        )
        monkeypatch.setattr(Path, "lstat", lambda _path: fake_stat)

        with pytest.raises(web_server.HTTPException) as exc_info:
            web_server._reject_media_link_components(
                tmp_path / "junction" / "clip.mp4",
                tmp_path,
            )
        assert exc_info.value.status_code == 403

    def test_get_media_uses_independent_image_and_video_size_caps(self, monkeypatch):
        from hermes_constants import get_hermes_home
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        cache_dir = get_hermes_home() / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        image = cache_dir / "large.png"
        video = cache_dir / "clip.mp4"
        image.write_bytes(b"12345")
        video.write_bytes(b"12345")

        monkeypatch.setattr(web_server, "_IMAGE_MEDIA_MAX_BYTES", 4)
        monkeypatch.setattr(web_server, "_VIDEO_MEDIA_MAX_BYTES", 5)

        image_resp = self.client.get("/api/media", params={"path": str(image)})
        video_resp = self.client.get("/api/media", params={"path": str(video)})
        assert image_resp.status_code == 413
        assert video_resp.status_code == 200

    def test_get_media_rejects_oversized_video(self, monkeypatch):
        from hermes_constants import get_hermes_home
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        video_dir = get_hermes_home() / "images"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "large.mp4"
        video.write_bytes(b"12345")
        monkeypatch.setattr(web_server, "_VIDEO_MEDIA_MAX_BYTES", 4)

        resp = self.client.get("/api/media", params={"path": str(video)})
        assert resp.status_code == 413

    def test_get_media_bounds_read_when_file_grows_after_open(self, monkeypatch):
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        def fake_open(*_args, **_kwargs):
            return io.BytesIO(b"12345"), Path("clip.mp4"), "video/mp4", True, 4

        monkeypatch.setattr(web_server, "_open_media_file", fake_open)
        monkeypatch.setattr(web_server, "_VIDEO_MEDIA_MAX_BYTES", 4)

        resp = self.client.get("/api/media", params={"path": "C:\\clip.mp4"})
        assert resp.status_code == 413

    def test_get_media_rejects_unsupported_extension(self):
        from hermes_constants import get_hermes_home

        img_dir = get_hermes_home() / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        env = img_dir / "leak.env"
        env.write_text("SECRET=1")

        resp = self.client.get("/api/media", params={"path": str(env)})
        assert resp.status_code == 415

    def test_get_media_query_token_does_not_unlock_data_url_endpoint(self):
        from starlette.testclient import TestClient

        from hermes_constants import get_hermes_home
        from hermes_cli.web_server import app, _SESSION_TOKEN

        image_dir = get_hermes_home() / "images"
        image_dir.mkdir(parents=True, exist_ok=True)
        image = image_dir / "private.png"
        image.write_bytes(b"image payload")

        client = TestClient(app)
        resp = client.get(
            "/api/media",
            params={"path": str(image), "token": _SESSION_TOKEN},
        )
        assert resp.status_code == 401

    def test_stream_media_file_supports_query_token_and_inline_headers(self):
        from starlette.testclient import TestClient

        from hermes_constants import get_hermes_home
        from hermes_cli.web_server import app, _SESSION_TOKEN

        video_dir = get_hermes_home() / "images"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "clip.mp4"
        video.write_bytes(b"0123456789")

        client = TestClient(app)
        resp = client.get(
            "/api/media/file",
            params={"path": str(video), "token": _SESSION_TOKEN},
        )

        assert resp.status_code == 200
        assert resp.content == b"0123456789"
        assert resp.headers["content-type"] == "video/mp4"
        assert resp.headers["accept-ranges"] == "bytes"
        assert resp.headers["content-disposition"].startswith("inline;")
        assert resp.headers["cache-control"] == "private, no-store"

    def test_stream_media_file_supports_range_requests(self):
        from starlette.testclient import TestClient

        from hermes_constants import get_hermes_home
        from hermes_cli.web_server import app, _SESSION_TOKEN

        video_dir = get_hermes_home() / "cache"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "range.webm"
        video.write_bytes(b"0123456789")

        client = TestClient(app)
        resp = client.get(
            "/api/media/file",
            params={"path": str(video), "token": _SESSION_TOKEN},
            headers={"Range": "bytes=2-5"},
        )

        assert resp.status_code == 206
        assert resp.content == b"2345"
        assert resp.headers["content-range"] == "bytes 2-5/10"
        assert resp.headers["content-length"] == "4"

    @pytest.mark.parametrize(
        ("range_header", "content", "content_range"),
        [
            ("bytes=5-", b"56789", "bytes 5-9/10"),
            ("bytes=-3", b"789", "bytes 7-9/10"),
            ("bytes=8-20", b"89", "bytes 8-9/10"),
        ],
    )
    def test_stream_media_file_supports_open_suffix_and_clamped_ranges(
        self, range_header, content, content_range
    ):
        from hermes_constants import get_hermes_home

        video_dir = get_hermes_home() / "cache"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "range.mp4"
        video.write_bytes(b"0123456789")

        resp = self.client.get(
            "/api/media/file",
            params={"path": str(video)},
            headers={"Range": range_header},
        )

        assert resp.status_code == 206
        assert resp.content == content
        assert resp.headers["content-range"] == content_range

    @pytest.mark.parametrize(
        "range_header",
        [
            "items=0-1",
            "bytes=20-30",
            "bytes=4-2",
            "bytes=0-1,3-4",
            "bytes=-0",
            b"bytes=\xb2-",
            b"bytes=-\xb2",
            f"bytes={'9' * 5000}-",
        ],
    )
    def test_stream_media_file_rejects_invalid_or_unsatisfiable_ranges(
        self, range_header
    ):
        from hermes_constants import get_hermes_home

        video_dir = get_hermes_home() / "cache"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "range-invalid.mp4"
        video.write_bytes(b"0123456789")

        resp = self.client.get(
            "/api/media/file",
            params={"path": str(video)},
            headers={"Range": range_header},
        )

        assert resp.status_code == 416
        assert resp.headers["content-range"] == "bytes */10"
        assert resp.headers["accept-ranges"] == "bytes"

    def test_stream_media_file_rejects_wrong_query_token(self):
        from starlette.testclient import TestClient

        from hermes_constants import get_hermes_home
        from hermes_cli.web_server import app

        video_dir = get_hermes_home() / "images"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "private.mp4"
        video.write_bytes(b"private video")

        client = TestClient(app)
        resp = client.get(
            "/api/media/file",
            params={"path": str(video), "token": "wrong-token"},
        )
        assert resp.status_code == 401

    def test_stream_media_file_rejects_non_video(self):
        from hermes_constants import get_hermes_home

        image_dir = get_hermes_home() / "images"
        image_dir.mkdir(parents=True, exist_ok=True)
        image = image_dir / "still.png"
        image.write_bytes(b"image payload")

        resp = self.client.get("/api/media/file", params={"path": str(image)})
        assert resp.status_code == 415

    def test_stream_media_file_rejects_path_blocked_by_delivery_policy(
        self, tmp_path, monkeypatch, _media_delivery_base
    ):
        monkeypatch.setenv("HERMES_DESKTOP", "1")
        monkeypatch.delenv("HERMES_MEDIA_DELIVERY_STRICT", raising=False)
        blocked_dir = tmp_path / "blocked-stream"
        blocked_dir.mkdir()
        video = blocked_dir / "secret.mp4"
        video.write_bytes(b"video payload")
        monkeypatch.setattr(
            _media_delivery_base,
            "_MEDIA_DELIVERY_DENIED_PREFIXES",
            (str(blocked_dir),),
        )

        resp = self.client.get("/api/media/file", params={"path": str(video)})
        assert resp.status_code == 403

    @pytest.mark.parametrize("endpoint", ["/api/media", "/api/media/file"])
    def test_media_rejects_external_path_for_nonlocal_request(
        self, endpoint, tmp_path, monkeypatch
    ):
        from starlette.testclient import TestClient

        from hermes_cli.web_server import (
            app,
            _SESSION_HEADER_NAME,
            _SESSION_TOKEN,
        )

        monkeypatch.setenv("HERMES_DESKTOP", "1")
        video = tmp_path / "remote.mp4"
        video.write_bytes(b"video payload")

        client = TestClient(app, client=("203.0.113.10", 50000))
        client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
        resp = client.get(endpoint, params={"path": str(video)})
        assert resp.status_code == 403

    def test_stream_media_file_enforces_stream_size_cap(self, monkeypatch):
        from hermes_constants import get_hermes_home
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        video_dir = get_hermes_home() / "cache"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "large-stream.mp4"
        video.write_bytes(b"12345")
        monkeypatch.setattr(web_server, "_VIDEO_MEDIA_STREAM_MAX_BYTES", 4)

        resp = self.client.get("/api/media/file", params={"path": str(video)})
        assert resp.status_code == 413

    def test_stream_media_file_never_reads_past_opened_size(self, monkeypatch):
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        def fake_open(*_args, **_kwargs):
            return io.BytesIO(b"012345"), Path("clip.mp4"), "video/mp4", True, 4

        monkeypatch.setattr(web_server, "_open_media_file", fake_open)
        monkeypatch.setattr(web_server, "_VIDEO_MEDIA_STREAM_MAX_BYTES", 4)

        resp = self.client.get(
            "/api/media/file",
            params={"path": "C:\\clip.mp4"},
        )
        assert resp.status_code == 200
        assert resp.content == b"0123"
        assert resp.headers["content-length"] == "4"

    def test_stream_media_file_closes_handle_when_range_parser_raises(
        self, monkeypatch
    ):
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        handle = io.BytesIO(b"0123")

        def fake_open(*_args, **_kwargs):
            return handle, Path("clip.mp4"), "video/mp4", True, 4

        def fail_range_parse(*_args, **_kwargs):
            raise ValueError("unexpected parser failure")

        monkeypatch.setattr(web_server, "_open_media_file", fake_open)
        monkeypatch.setattr(web_server, "_parse_media_range", fail_range_parse)
        request = SimpleNamespace(headers={})

        with pytest.raises(ValueError, match="unexpected parser failure"):
            asyncio.run(web_server.stream_media_file(request, "C:\\clip.mp4"))
        assert handle.closed

    def test_stream_media_file_closes_handle_when_response_building_raises(
        self, monkeypatch
    ):
        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        handle = io.BytesIO(b"0123")

        def fake_open(*_args, **_kwargs):
            return handle, Path("clip.mp4"), "video/mp4", True, 4

        def fail_quote(*_args, **_kwargs):
            raise ValueError("unexpected response failure")

        monkeypatch.setattr(web_server, "_open_media_file", fake_open)
        monkeypatch.setattr(web_server.urllib.parse, "quote", fail_quote)
        request = SimpleNamespace(headers={})

        with pytest.raises(ValueError, match="unexpected response failure"):
            asyncio.run(web_server.stream_media_file(request, "C:\\clip.mp4"))
        assert handle.closed

    def test_open_media_file_rejects_changed_path(self, monkeypatch):
        from hermes_constants import get_hermes_home

        video_dir = get_hermes_home() / "cache"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "changed.mp4"
        video.write_bytes(b"video payload")
        monkeypatch.setattr(os.path, "samestat", lambda *_args: False)

        resp = self.client.get("/api/media/file", params={"path": str(video)})
        assert resp.status_code == 403

    def test_open_media_file_rejects_hard_links(self, tmp_path):
        from hermes_constants import get_hermes_home

        source = tmp_path / "credential-source"
        source.write_bytes(b"sensitive payload")
        video_dir = get_hermes_home() / "cache"
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "linked.mp4"
        try:
            os.link(source, video)
        except OSError as exc:
            pytest.skip(f"hard links unavailable: {exc}")

        assert video.stat().st_nlink > 1
        resp = self.client.get("/api/media/file", params={"path": str(video)})
        assert resp.status_code == 403

    def test_stream_media_file_closes_handle_on_client_disconnect(self):
        from starlette.requests import ClientDisconnect

        from hermes_cli.web_routers import cn_media as web_server  # v0.23.6: /api/media moved to web_routers/cn_media.py

        handle = io.BytesIO(b"0123")
        response = web_server._ClosingStreamingResponse(
            web_server._iter_media_file(handle, 0, 4),
            close_handle=handle,
            media_type="video/mp4",
        )

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("client disconnected")

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        with pytest.raises(ClientDisconnect):
            asyncio.run(response(scope, receive, send))
        assert handle.closed

    def test_local_dashboard_request_requires_host_and_client(self, monkeypatch):
        from hermes_cli import web_server
        from hermes_cli.web_routers import cn_media  # v0.23.6: media helpers moved here

        monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
        request = SimpleNamespace(
            app=web_server.app,
            url=SimpleNamespace(hostname="localhost"),
            client=None,
        )
        assert cn_media._local_dashboard_request(request) is False

    @pytest.mark.parametrize(
        "header",
        ["forwarded", "x-forwarded-for", "x-real-ip"],
    )
    def test_media_rejects_external_path_from_forwarded_request(
        self, header, tmp_path, monkeypatch
    ):
        from hermes_constants import get_hermes_home

        monkeypatch.setenv("HERMES_DESKTOP", "1")
        video = tmp_path / "forwarded.mp4"
        video.write_bytes(b"video payload")

        resp = self.client.get(
            "/api/media/file",
            params={"path": str(video)},
            headers={header: "203.0.113.10"},
        )
        assert resp.status_code == 403

        # Trusted gateway-root media remains available through a proxy; only
        # the desktop-only external path expansion is denied.
        cache_dir = get_hermes_home() / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        trusted = cache_dir / "trusted.mp4"
        trusted.write_bytes(b"trusted video")
        trusted_resp = self.client.get(
            "/api/media/file",
            params={"path": str(trusted)},
            headers={header: "203.0.113.10"},
        )
        assert trusted_resp.status_code == 200

    def test_get_session_messages_clamps_negative_pagination(self):
        from hermes_state import SessionDB

        db = SessionDB()
        try:
            db.create_session(session_id="negative-pagination", source="desktop")
            db.append_message(session_id="negative-pagination", role="user", content="hidden")
        finally:
            db.close()

        resp = self.client.get(
            "/api/sessions/negative-pagination/messages?limit=-1&offset=-7"
        )
        # dev-020 validates pagination params (Query(ge=0)): negative values
        # are rejected with 422 before they can reach the query layer — same
        # guarantee (no LIMIT -1 / negative OFFSET in SQLite) via rejection
        # instead of silent clamping.
        assert resp.status_code == 422



class TestCnBuildSchemaFromConfig:
    """[CN-fork] fork 独有用例（原 TestBuildSchemaFromConfig；来源提交 bcabc26d40）。"""

    def test_voice_provider_schema_overrides(self):
        """Voice settings expose controls that match their runtime values."""
        from hermes_cli.web_server_config import CONFIG_SCHEMA

        expected_types = {
            "stt.local.language": "string",
            "stt.elevenlabs.language_code": "string",
            "stt.elevenlabs.tag_audio_events": "boolean",
            "stt.elevenlabs.diarize": "boolean",
            "tts.edge.voice": "string",
            "tts.openai.model": "select",
            "tts.openai.voice": "select",
            "tts.elevenlabs.voice_id": "string",
            "tts.elevenlabs.model_id": "string",
            "tts.neutts.device": "select",
            "tts.xai.speed": "number",
        }

        for key, expected_type in expected_types.items():
            assert CONFIG_SCHEMA[key]["type"] == expected_type

        assert CONFIG_SCHEMA["tts.openai.model"]["options"] == [
            "gpt-4o-mini-tts",
            "gpt-4o-tts",
            "tts-1",
            "tts-1-hd",
        ]
        assert CONFIG_SCHEMA["tts.openai.voice"]["options"] == [
            "alloy",
            "ash",
            "ballad",
            "cedar",
            "coral",
            "echo",
            "fable",
            "marin",
            "nova",
            "onyx",
            "sage",
            "shimmer",
            "verse",
        ]
        assert CONFIG_SCHEMA["tts.neutts.device"]["options"] == [
            "cpu",
            "cuda",
            "mps",
        ]
        assert CONFIG_SCHEMA["tts.xai.speed"]["minimum"] == 0.7
        assert CONFIG_SCHEMA["tts.xai.speed"]["maximum"] == 1.5



class TestCnConfigRoundTrip:
    """[CN-fork] fork 独有用例（原 TestConfigRoundTrip；来源提交 09f199097c, 22e724f791）。"""

    @pytest.fixture(autouse=True)
    def _setup(self):
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")
        from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN
        self.client = TestClient(app)
        self.client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    def test_get_config_seeds_missing_config_file(self):
        """GET /api/config should create the first-run starter config.yaml."""
        from hermes_constants import get_hermes_home

        config_path = get_hermes_home() / "config.yaml"
        config_path.unlink(missing_ok=True)

        resp = self.client.get("/api/config")

        assert resp.status_code == 200
        assert config_path.exists()
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8", errors="replace"))
        assert raw["_config_version"] == DEFAULT_CONFIG["_config_version"]
        assert raw["model"] == {"provider": "", "default": ""}
        assert raw["providers"] == {}
        assert "agent" not in raw

    def test_partial_config_update_preserves_providers(self):
        """A focused form save must not erase an omitted provider mapping."""
        from hermes_cli.config import read_raw_config, save_config

        provider = {
            "name": "Hermes E2E",
            "api": "http://127.0.0.1:18099/v1",
            "api_key": "synthetic-test-key",
            "models": {"e2e-model": {}},
        }
        save_config({
            "providers": {"custom:e2e": provider},
            "memory": {"memory_char_limit": 2200},
        })

        response = self.client.put(
            "/api/config",
            json={"config": {"memory": {"memory_char_limit": 2201}}},
        )

        assert response.status_code == 200
        persisted = read_raw_config()
        assert persisted["memory"]["memory_char_limit"] == 2201
        assert persisted["providers"] == {"custom:e2e": provider}

    def test_explicit_empty_providers_mapping_still_deletes_providers(self):
        """Provider management owns the whole mapping when it sends the key."""
        from hermes_cli.config import read_raw_config, save_config

        save_config({
            "providers": {
                "custom:e2e": {
                    "name": "Hermes E2E",
                    "api": "http://127.0.0.1:18099/v1",
                },
            },
        })

        response = self.client.put(
            "/api/config",
            json={"config": {"providers": {}}},
        )

        assert response.status_code == 200
        assert not read_raw_config().get("providers")



class TestCnModelContextLength:
    """[CN-fork] fork 独有用例（原 TestModelContextLength；来源提交 09f199097c）。"""

    def test_denormalize_writes_context_length_into_explicit_model_dict(self):
        """Desktop provider saves send model metadata as an explicit dict."""
        from hermes_cli.web_server_config import _denormalize_config_from_web

        result = _denormalize_config_from_web({
            "model": {
                "default": "hermes-e2e-model",
                "provider": "custom:e2e",
                "base_url": "http://127.0.0.1:18099/v1",
            },
            "model_context_length": 200000,
        })

        assert result["model"]["context_length"] == 200000
        assert "model_context_length" not in result

    def test_denormalize_zero_clears_explicit_model_dict_override(self):
        from hermes_cli.web_server_config import _denormalize_config_from_web

        result = _denormalize_config_from_web({
            "model": {
                "default": "hermes-e2e-model",
                "provider": "custom:e2e",
                "context_length": 200000,
            },
            "model_context_length": 0,
        })

        assert "context_length" not in result["model"]

    def test_denormalize_preserves_explicit_dict_context_when_virtual_field_is_omitted(self):
        from hermes_cli.web_server_config import _denormalize_config_from_web

        result = _denormalize_config_from_web({
            "model": {
                "default": "hermes-e2e-model",
                "provider": "custom:e2e",
                "context_length": 128000,
            },
        })

        assert result["model"]["context_length"] == 128000
