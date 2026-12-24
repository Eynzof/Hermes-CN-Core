"""Behaviour-contract tests for terminal_backends/output_decode.py (P-155)."""

from __future__ import annotations

import codecs
import io
import pytest

from terminal_backends.environment_output import _BoundedOutputCollector, _drain_stdout
from terminal_backends.output_decode import (
    SmartStreamDecoder,
    decode_windows_bytes,
    make_stream_decoder,
)


def _feed_in_chunks(decoder: SmartStreamDecoder, payload: bytes, chunk_size: int) -> str:
    out: list[str] = []
    for i in range(0, len(payload), chunk_size):
        out.append(decoder.decode(payload[i : i + chunk_size]))
    out.append(decoder.decode(b"", final=True))
    return "".join(out)


class TestWindowsLineAwareDecoding:
    @pytest.mark.parametrize("chunk_size", [1, 3, 7, 64, 4096])
    def test_mixed_utf8_and_gbk_lines_decode_cleanly_across_chunk_sizes(self, chunk_size):
        utf8_line = "构建开始：加载配置完成\n"
        gbk_line = "错误: 找不到或无法加载主类 org.example.Main\n"
        utf8_tail = "完成退出码=1\n"
        payload = utf8_line.encode("utf-8") + gbk_line.encode("gbk") + utf8_tail.encode("utf-8")

        decoder = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk")
        decoded = _feed_in_chunks(decoder, payload, chunk_size)

        assert decoded == utf8_line + gbk_line + utf8_tail
        assert "\ufffd" not in decoded

    def test_multibyte_utf8_split_across_4096_byte_boundary(self):
        # Position a 3-byte Chinese character so it straddles byte offset 4096.
        prefix = "a" * 4095
        line = f"{prefix}中文边界测试\n"
        payload = line.encode("utf-8")

        win_decoder = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk")
        posix_decoder = SmartStreamDecoder(is_windows=False)

        assert _feed_in_chunks(win_decoder, payload, 4096) == line
        assert _feed_in_chunks(posix_decoder, payload, 4096) == line

    @pytest.mark.parametrize("chunk_size", [5, 16, 40])
    def test_overlong_newline_free_utf8_and_gbk_lines_preserve_char_boundaries(self, chunk_size):
        utf8_text = "超长无换行中文输出测试" * 6
        gbk_text = "系统原生报错信息无换行" * 6

        win_utf8 = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk", max_buffer_bytes=32)
        assert _feed_in_chunks(win_utf8, utf8_text.encode("utf-8"), chunk_size) == utf8_text

        win_gbk = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk", max_buffer_bytes=32)
        assert _feed_in_chunks(win_gbk, gbk_text.encode("gbk"), chunk_size) == gbk_text

    def test_eof_truncated_utf8_keeps_single_replacement_contract(self):
        truncated = "你好".encode() + "世".encode()[:2]
        decoder = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk")
        assert decoder.decode(truncated) == ""
        assert decoder.decode(b"", final=True) == "你好\ufffd"

    def test_ascii_prompt_without_newline_flushes_immediately(self):
        decoder = SmartStreamDecoder(is_windows=True, fallback_encoding="gbk")
        assert decoder.decode(b"Password: ") == "Password: "
        assert decoder.decode(b"", final=True) == ""

    def test_unknown_fallback_encoding_degrades_to_utf8_replace(self):
        assert decode_windows_bytes(b"ok\xff\xfe", fallback_encoding="no-such-codec-xyz") == "ok\ufffd\ufffd"


class TestPosixByteIdentityAndDrainWiring:
    @pytest.mark.parametrize("chunk_size", [1, 3, 7, 4096])
    def test_posix_decoder_matches_incremental_utf8_chunk_for_chunk(self, chunk_size):
        payload = (
            "你好世界\n".encode()
            + b"raw-invalid:\x80\xff\n"
            + "尾截断".encode()[:-1]
        )
        smart = SmartStreamDecoder(is_windows=False)
        baseline = codecs.getincrementaldecoder("utf-8")(errors="replace")

        for i in range(0, len(payload), chunk_size):
            piece = payload[i : i + chunk_size]
            assert smart.decode(piece) == baseline.decode(piece)
        assert smart.decode(b"", final=True) == baseline.decode(b"", final=True)

    def test_drain_stdout_streams_split_multibyte_chunks_via_stream_decoder(self):
        text = "第一行中文\n第二行测试"
        raw = text.encode("utf-8")

        class _FakeProc:
            def __init__(self, chunks):
                self.stdout = iter(chunks)

            def poll(self):
                return 0

        # Split right inside a 3-byte UTF-8 sequence across chunks.
        chunks = [raw[:4], raw[4:10], raw[10:]]
        collector = _BoundedOutputCollector(max_chars=10_000)
        _drain_stdout(_FakeProc(chunks), collector)
        assert collector.render() == text

    def test_drain_stdout_flushes_truncated_utf8_at_eof(self):
        raw = "你好".encode() + "世".encode()[:2]

        class _FakeProc:
            def __init__(self, stream):
                self.stdout = stream

            def poll(self):
                return 0

        collector = _BoundedOutputCollector(max_chars=10_000)
        _drain_stdout(_FakeProc(io.BytesIO(raw)), collector)
        assert collector.render() == "你好\ufffd"


@pytest.mark.platforms("windows")
def test_native_windows_default_stream_decoder():
    decoder = make_stream_decoder()
    line = "Windows 原生输出\n"
    assert decoder.decode(line.encode("utf-8")) + decoder.decode(b"", final=True) == line
