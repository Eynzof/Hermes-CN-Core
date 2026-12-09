"""[CN-fork] 从 tests/hermes_cli/test_update_check.py 迁出的 fork 独有用例（fdc32ee5f8）。

打包（PyInstaller 冻结）内核查询更新时忽略源码缓存，`hermes --version` 提示去桌面端
「软件更新」检查。官方 v0.23.6 删除了 test_update_check.py（ae2452c288：banner 的更新探测
交给 hermes_cli/source_check.py），check_for_updates 也从 hermes_cli.banner 搬到了
hermes_cli.source_check，返回值从整数改成状态字典；冻结运行时返回 reason=frozen-runtime。
"""

import json
import sys
import time

import pytest


@pytest.mark.parametrize("behind", [0, 3])
def test_frozen_cli_uses_desktop_update_source(tmp_path, monkeypatch, capsys, behind):
    from hermes_cli import __version__
    from hermes_cli._startup_fast import print_fast_version_info
    from hermes_cli.source_check import check_for_updates

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cache = tmp_path / ".update_check"
    source_status = json.dumps({"ts": time.time(), "behind": behind, "ver": __version__})
    cache.write_text(source_status)
    status = check_for_updates(home=tmp_path)
    assert status["behind"] is None and status["reason"] == "frozen-runtime"
    print_fast_version_info()
    output = capsys.readouterr().out
    assert "桌面端「软件更新」" in output
    assert "Up to date" not in output
    assert "commits behind" not in output
    assert cache.read_text() == source_status
