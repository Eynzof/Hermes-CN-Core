"""Tests for the Windows mixed-encoding output decoder (tools/environments/output_decode.py)."""

import io

import pytest

from tools.environments.output_decode import (
    SmartStreamDecoder,
    decode_windows_bytes,
    make_stream_decoder,
)

GBK_LINE = "错误: 找不到或无法加载主类 org.codehaus.plexus.classworlds.launcher.Launcher\n"
UTF8_LINE = "错误: 无法解析 UTF-8 中文行\n"


class _FakeStdout:
    """Iterable/streamless stdout whose fileno() fails → non-fd drain path."""

    def __init__(self, chunks):
        self._chunks = chunks

    def fileno(self):
        raise io.UnsupportedOperation("no fileno")

    def __iter__(self):
        return iter(self._chunks)


class _FakeProc:
    def __init__(self, chunks):
        self.stdout = _FakeStdout(chunks)

    def poll(self):
        return 0


def _collect(chunks, *, is_windows=True, fallback_encoding="gbk"):
    dec = SmartStreamDecoder(is_windows=is_windows, fallback_encoding=fallback_encoding)
    out = [dec.decode(c) for c in chunks]
    out.append(dec.decode(b"", final=True))
    return "".join(out)


def test_decode_windows_bytes_utf8_and_gbk():
    text = "错误: 测试\n"
    assert decode_windows_bytes(text.encode("utf-8"), fallback_encoding="gbk") == text
    assert decode_windows_bytes(text.encode("gbk"), fallback_encoding="gbk") == text
    assert decode_windows_bytes(b"", fallback_encoding="gbk") == ""


@pytest.mark.parametrize("is_windows", [True, False])
def test_utf8_split_across_chunks_lossless(is_windows):
    text = "ASCII line\n错误: 测试 😀\n"
    data = text.encode("utf-8")
    for size in (1, 3, 4096):
        chunks = [data[i : i + size] for i in range(0, len(data), size)]
        assert _collect(chunks, is_windows=is_windows, fallback_encoding="utf-8") == text


def test_gbk_split_mid_character_lossless():
    data = GBK_LINE.encode("gbk")
    # 1-byte chunks split every 2-byte GBK char across reads.
    chunks = [data[i : i + 1] for i in range(len(data))]
    got = _collect(chunks, is_windows=True, fallback_encoding="gbk")
    assert got == GBK_LINE
    assert "\ufffd" not in got


def test_mixed_stream_decodes_each_line_and_flushes_ascii_prompt():
    dec = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk")
    stream = UTF8_LINE.encode("utf-8") + GBK_LINE.encode("gbk") + b"Password: "
    first = dec.decode(stream)
    assert UTF8_LINE in first
    assert GBK_LINE in first
    assert "\ufffd" not in first
    # Trailing ASCII prompt without newline streams immediately.
    assert first.endswith("Password: ")
    assert dec.decode(b"", final=True) == ""


def test_non_ascii_partial_line_held_until_newline():
    dec = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk")
    data = GBK_LINE.encode("gbk")
    head = dec.decode(data[:5])
    assert head == ""  # held: partial non-ASCII line
    rest = dec.decode(data[5:])
    assert rest == GBK_LINE


def test_huge_single_line_binary_blob_is_bounded_and_never_raises():
    dec = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk", max_buffer_bytes=1024)
    blob = bytes(range(1, 256)) * 100  # ~25 KiB, no newline
    out = []
    for i in range(0, len(blob), 512):
        out.append(dec.decode(blob[i : i + 512]))
    out.append(dec.decode(b"", final=True))
    result = "".join(out)
    assert result  # flushed progressively
    assert len(dec._buf) <= 1024 + 512


def test_drain_stdout_decodes_gbk_stderr_lines(monkeypatch):
    from tools.environments import base_output

    monkeypatch.setattr(base_output.os, "name", "nt")
    # The production fallback is the host ANSI code page (`mbcs`, only meaningful on a Windows
    # host), so name the codec the way a CP936 host would resolve it: the split-chunk drain is
    # what this test pins, not the host's locale.
    monkeypatch.setattr(
        base_output, "make_stream_decoder",
        lambda **_: SmartStreamDecoder(is_windows=True, fallback_encoding="gbk"))
    chunks = [GBK_LINE.encode("gbk")[i : i + 7] for i in range(0, len(GBK_LINE.encode("gbk")), 7)]
    collector = base_output._BoundedOutputCollector(100_000)
    base_output._drain_stdout(_FakeProc(chunks), collector)
    text = collector.render()
    assert "找不到或无法加载主类" in text
    assert "\ufffd" not in text


def test_local_windows_env_defaults_set_python_utf8_and_no_java_tool_options(monkeypatch):
    from tools.environments import local

    monkeypatch.setattr(local, "_IS_WINDOWS", True)
    env = {}
    local._apply_windows_msys_bash_env_defaults(env)
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "JAVA_TOOL_OPTIONS" not in env

    override = {"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp936"}
    local._apply_windows_msys_bash_env_defaults(override)
    assert override["PYTHONUTF8"] == "0"
    assert override["PYTHONIOENCODING"] == "cp936"


def test_make_stream_decoder_factory_defaults():
    dec = make_stream_decoder(is_windows=True)
    assert isinstance(dec, SmartStreamDecoder)


def test_lf_terminated_gbk_line_ending_in_utf8_prefix_bytes_decodes_cleanly():
    # Regression: GBK characters whose 2 bytes look like a truncated 3-byte UTF-8
    # prefix (e.g. '刖' = 0xeb 0xbe) must NOT turn into U+FFFD on complete lines.
    line = "error: 刖\n"
    got = _collect([line.encode("gbk")], is_windows=True, fallback_encoding="gbk")
    assert got == line
    assert "\ufffd" not in got
    assert decode_windows_bytes("error: 刖".encode("gbk"), fallback_encoding="gbk") == "error: 刖"


def test_eof_truncated_utf8_keeps_single_replacement_char():
    # At EOF without a newline, a truncated UTF-8 sequence keeps the single-U+FFFD contract.
    got = _collect([b"ok \xe2\x82"], is_windows=True, fallback_encoding="gbk")
    assert got == "ok \ufffd"
