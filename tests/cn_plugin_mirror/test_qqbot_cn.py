"""[CN-fork] P-038: QQ Bot's ffmpeg conversion hides its console window on Windows."""
from __future__ import annotations

import asyncio

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


def test_hidden_console_kwargs_follow_platform(monkeypatch):
    qq = load_mirror_plugin("qqbot", "adapter")
    import hermes_cli._subprocess_compat as compat

    monkeypatch.setattr(compat, "IS_WINDOWS", False)
    assert qq._hidden_console_kwargs() == {}
    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat, "windows_hide_flags", lambda: 0x08000000)
    assert qq._hidden_console_kwargs() == {"creationflags": 0x08000000}


def test_ffmpeg_conversion_passes_hidden_console_flags(monkeypatch, tmp_path):
    qq = load_mirror_plugin("qqbot", "adapter")
    monkeypatch.setattr(qq, "_hidden_console_kwargs", lambda: {"creationflags": 123})
    captured = {}

    class _Proc:
        returncode = 1
        stderr = None

        async def wait(self):
            return 1

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(qq.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(qq.QQAdapter, "_log_tag", property(lambda self: "QQBot"))
    adapter = object.__new__(qq.QQAdapter)
    result = asyncio.run(adapter._convert_ffmpeg_to_wav(str(tmp_path / "in.amr"), str(tmp_path / "out.wav")))
    assert result is None
    assert captured["creationflags"] == 123
