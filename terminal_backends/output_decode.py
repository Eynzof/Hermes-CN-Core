"""Line-aware stream decoding for child-process output.

On Chinese Windows hosts the ANSI code page is CP936/GBK: native executables
(``java.exe``, ``javac.exe``, ``cmd.exe``, localized diagnostics) write stderr in
GBK while bash, Python (``PYTHONUTF8=1``) and Maven write UTF-8 into the same
merged stdout+stderr stream. Hard-decoding everything as UTF-8 with
``errors="replace"`` turns the GBK lines into ``U+FFFD`` mojibake and hides the
real error text from the model.

``SmartStreamDecoder`` decodes each complete line independently (UTF-8 strict
first, then the system fallback codec, then ``errors="replace"``), holding any
trailing partial non-ASCII line so a multibyte sequence split across 4096-byte
``os.read`` chunks is never torn in half. On POSIX it delegates straight to an
incremental UTF-8 decoder: zero overhead, byte-identical to the baseline.
"""

from __future__ import annotations

import codecs
import os


def decode_windows_bytes(
    data: bytes,
    *,
    fallback_encoding: str = "mbcs",
    preserve_truncated_utf8: bool = False,
) -> str:
    """Decode a byte line: UTF-8 strict -> *fallback_encoding* strict -> replace.

    When *preserve_truncated_utf8* is True (only at EOF without a trailing newline),
    a valid UTF-8 prefix cut off at the end of *data* keeps the historical single-U+FFFD
    contract instead of falling through to the ANSI code page.
    """
    if not data:
        return ""
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        if (
            preserve_truncated_utf8
            and exc.end == len(data)
            and exc.reason.startswith("unexpected end")
        ):
            return data.decode("utf-8", errors="replace")
    try:
        return data.decode(fallback_encoding, errors="strict")
    except (UnicodeDecodeError, LookupError):
        pass
    try:
        return data.decode(fallback_encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


class SmartStreamDecoder:
    """Incremental decoder that tolerates mixed UTF-8 / GBK lines on Windows.

    Signature mirrors ``codecs.IncrementalDecoder`` for the method the drain
    loops call: ``decode(chunk, final=False)``.
    """

    def __init__(
        self,
        *,
        is_windows: bool | None = None,
        fallback_encoding: str = "mbcs",
        max_buffer_bytes: int = 16384,
    ) -> None:
        self._is_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
        self._fallback_encoding = fallback_encoding
        self._max_buffer_bytes = max(16, int(max_buffer_bytes))
        self._buf = bytearray()
        self._posix_decoder = None
        if not self._is_windows:
            self._posix_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _decode_lines(self, head: bytes) -> str:
        """Decode a block of complete ``\\n``-terminated lines independently."""
        parts = head.split(b"\n")
        out: list[str] = []
        for part in parts[:-1]:
            out.append(decode_windows_bytes(part, fallback_encoding=self._fallback_encoding))
            out.append("\n")
        return "".join(out)

    def _flush_overlong_buffer(self) -> str:
        """Emit a bounded prefix of an overlong newline-free line on a character boundary.

        Splitting blindly at ``len - 3`` can slice a 3-byte UTF-8 character in half and
        force the entire prefix through the GBK fallback as mojibake. Probe valid
        UTF-8 boundaries first, then fallback-encoding boundaries, before falling back
        to a raw ``len - 3`` cut for corrupt binary streams.
        """
        n = len(self._buf)
        for cut in range(n, max(0, n - 4), -1):
            try:
                text = bytes(self._buf[:cut]).decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                continue
            del self._buf[:cut]
            return text
        for cut in range(n, max(0, n - 2), -1):
            try:
                text = bytes(self._buf[:cut]).decode(self._fallback_encoding, errors="strict")
            except (UnicodeDecodeError, LookupError):
                continue
            del self._buf[:cut]
            return text
        cut = max(0, n - 3)
        if not cut:
            return ""
        prefix = bytes(self._buf[:cut])
        del self._buf[:cut]
        return decode_windows_bytes(prefix, fallback_encoding=self._fallback_encoding)

    def _decode_windows(self, chunk: bytes, final: bool) -> str:
        if chunk:
            self._buf.extend(chunk)
        pieces: list[str] = []
        if not self._buf:
            return ""
        idx = self._buf.rfind(b"\n")
        if idx >= 0:
            head = bytes(self._buf[: idx + 1])
            del self._buf[: idx + 1]
            pieces.append(self._decode_lines(head))
        if self._buf:
            if final:
                pieces.append(
                    decode_windows_bytes(
                        bytes(self._buf),
                        fallback_encoding=self._fallback_encoding,
                        preserve_truncated_utf8=True,
                    )
                )
                self._buf.clear()
            elif len(self._buf) >= self._max_buffer_bytes:
                flushed = self._flush_overlong_buffer()
                if flushed:
                    pieces.append(flushed)
            elif all(b < 0x80 for b in self._buf):
                pieces.append(
                    decode_windows_bytes(bytes(self._buf), fallback_encoding=self._fallback_encoding)
                )
                self._buf.clear()
        return "".join(pieces)

    def decode(self, chunk: bytes, final: bool = False) -> str:
        if not self._is_windows:
            assert self._posix_decoder is not None
            return self._posix_decoder.decode(chunk, final)
        return self._decode_windows(chunk or b"", final)


def make_stream_decoder(
    *, is_windows: bool | None = None, fallback_encoding: str = "mbcs"
) -> SmartStreamDecoder:
    """Factory used by the foreground/background/PTY drain loops."""
    return SmartStreamDecoder(is_windows=is_windows, fallback_encoding=fallback_encoding)
