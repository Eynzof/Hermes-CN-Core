"""[CN-fork] e3725e3726: Honcho's consent-screen config path uses forward slashes on Windows."""
from __future__ import annotations

from pathlib import PureWindowsPath

from tests.cn_plugin_mirror.conftest import load_mirror_plugin


class _WinPath(PureWindowsPath):
    @classmethod
    def home(cls):
        return cls("C:/Users/tester")


def test_display_config_path_is_posix_style_on_windows(monkeypatch):
    oauth_flow = load_mirror_plugin("honcho", "oauth_flow")
    monkeypatch.setattr(oauth_flow, "Path", _WinPath)
    assert oauth_flow._display_config_path(r"C:\Users\tester\.honcho\config.json") == "~/.honcho/config.json"
    assert oauth_flow._display_config_path(r"D:\elsewhere\honcho.json") == "honcho.json"
