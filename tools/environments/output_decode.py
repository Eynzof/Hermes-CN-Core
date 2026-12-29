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

import codecs
import os


def decode_windows_bytes(
    data: bytes,
    *,
    fallback_encoding: str = "mbcs",
    preserve_truncated_utf8: bool = False,
) -> str:
    """Decode a byte line: UTF-8 strict → *fallback_encoding* strict → replace.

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

    Signature mirrors ``codecs.IncrementalDecoder`` for the two methods the
    drain loops call: ``decode(chunk, final=False)``.
    """

    def __init__(
        self,
        *,
        is_windows: bool | None = None,
        fallback_encoding: str = "mbcs",
        max_buffer_bytes: int = 16384,
    ):
        self._is_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
        self._fallback_encoding = fallback_encoding
        self._max_buffer_bytes = max(16, int(max_buffer_bytes))
        self._buf = bytearray()
        self._posix_decoder = None
        if not self._is_windows:
            # POSIX: byte-identical to the historical incremental UTF-8 replace decoder.
            self._posix_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    # -- Windows path -------------------------------------------------------
    def _decode_lines(self, head: bytes) -> str:
        """Decode a block of complete ``\\n``-terminated lines independently."""
        parts = head.split(b"\n")
        out: list[str] = []
        # head ends with b"\n", so parts[-1] is b"".
        for part in parts[:-1]:
            out.append(decode_windows_bytes(part, fallback_encoding=self._fallback_encoding))
            out.append("\n")
        return "".join(out)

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
                # Unbounded single-line output (progress bars / binary blob): flush
                # everything except at most 3 trailing bytes so a split 2-byte GBK
                # or 3/4-byte UTF-8 sequence can still complete on the next chunk.
                cut = max(0, len(self._buf) - 3)
                if cut:
                    prefix = bytes(self._buf[:cut])
                    del self._buf[:cut]
                    pieces.append(
                        decode_windows_bytes(prefix, fallback_encoding=self._fallback_encoding)
                    )
            elif all(b < 0x80 for b in self._buf):
                # Pure ASCII (interactive prompt without newline): streaming it
                # immediately can never split a multibyte character.
                pieces.append(decode_windows_bytes(bytes(self._buf), fallback_encoding=self._fallback_encoding))
                self._buf.clear()
        return "".join(pieces)

    # -- public -------------------------------------------------------------
    def decode(self, chunk: bytes, final: bool = False) -> str:
        if not self._is_windows:
            return self._posix_decoder.decode(chunk, final)  # type: ignore[union-attr]
        return self._decode_windows(chunk or b"", final)


def make_stream_decoder(*, is_windows: bool | None = None) -> SmartStreamDecoder:
    """Factory used by the foreground/background/PTY drain loops."""
    return SmartStreamDecoder(is_windows=is_windows)
