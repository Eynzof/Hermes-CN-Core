"""[CN-fork] P-037: GBK/GB18030 text files read as transcoded UTF-8 instead of "binary file".

Real LocalEnvironment, same path as the UTF-16 rescue (tests/tools/test_utf16_read.py).
"""

import os

import pytest

from terminal_backends.local import LocalEnvironment
from tools.builtin.files.operations import ShellFileOperations


@pytest.fixture
def fops(tmp_path):
    env = LocalEnvironment(cwd=str(tmp_path))
    return ShellFileOperations(env, cwd=str(tmp_path))


@pytest.mark.parametrize("encoding", ["gbk", "gb18030"])
def test_gbk_text_transcodes(fops, tmp_path, encoding):
    path = tmp_path / f"{encoding}.txt"
    path.write_bytes("客户名单\r\n张三,北京\r\nLi Si,上海\r\n".encode(encoding))
    result = fops.read_file(str(path))
    assert result.error is None and result.is_binary is False
    assert "张三,北京" in result.content and "Li Si,上海" in result.content
    assert "GB18030" in (result.hint or "")


def test_gbk_csv_page(fops, tmp_path):
    path = tmp_path / "export.csv"
    path.write_bytes("".join(f"第{i}行,数据\n" for i in range(1, 51)).encode("gbk"))
    result = fops.read_file(str(path), offset=10, limit=5)
    assert "第10行" in result.content and "第14行" in result.content and "第15行" not in result.content
    assert result.truncated is True


@pytest.mark.parametrize("payload", [
    b"\x89PNG\r\n\x1a\n" + os.urandom(2048),  # NUL-bearing binary
    "caf\u00e9 cr\u00e8me\n".encode("latin-1") * 20,  # not GB18030 and no CJK
    bytes(range(1, 32)) * 40 + "中".encode("gbk"),  # control-heavy
])
def test_non_text_stays_binary(fops, tmp_path, payload):
    path = tmp_path / "blob.dat"
    path.write_bytes(payload)
    assert fops.read_file(str(path)).is_binary is True
