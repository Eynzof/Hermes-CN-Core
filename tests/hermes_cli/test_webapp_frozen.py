"""[CN-fork] P-201: Frozen-runtime Webapp renderer guard and gateway tickets CLI dispatch."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hermes_cli import _frozen_entry, webapp


def test_prepare_webapp_renderer_frozen_without_dist_gives_clear_guidance(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv(webapp.DIST_ENV, raising=False)

    called = {"build": False}

    def _forbid_build(*_args, **_kwargs):
        called["build"] = True
        raise AssertionError("frozen runtime must never invoke source_build")

    from hermes_cli import source_build

    monkeypatch.setattr(source_build, "build_source_webapp", _forbid_build)

    with pytest.raises(webapp.WebappBuildError) as exc_info:
        webapp.prepare_webapp_renderer(tmp_path)

    msg = str(exc_info.value)
    assert called["build"] is False
    assert webapp.DIST_ENV in msg
    assert "远程网页访问" in msg
    assert "浏览器中打开社区桌面版" not in msg
    assert "当前版本不支持安装额外的组件" not in msg


def test_prepare_webapp_renderer_frozen_uses_packaged_dist_env(
    tmp_path: Path, monkeypatch
) -> None:
    dist = tmp_path / "cn-webapp-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>CN</title>", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv(webapp.DIST_ENV, str(dist))

    resolved = webapp.prepare_webapp_renderer(tmp_path)
    assert resolved == dist


def test_frozen_entry_dispatches_gateway_tickets_cli_and_refuses_inline_code(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["hermes", "-m", "hermes_cli.main", "gateway", "tickets", "--probe"]
    )
    _frozen_entry.dispatch()
    assert sys.argv == ["hermes", "gateway", "tickets", "--probe"]

    monkeypatch.setattr(sys, "argv", ["hermes", "-I", "-c", "import gateway; print(1)"])
    with pytest.raises(SystemExit) as exc_info:
        _frozen_entry.dispatch()
    assert exc_info.value.code == 2
