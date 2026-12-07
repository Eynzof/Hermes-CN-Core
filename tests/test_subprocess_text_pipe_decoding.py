"""Regression test for UTF-8 subprocess output with hostile bytes.

Bug class: ``subprocess.run(..., text=True)`` without ``encoding=``/``errors=``
decodes the child's pipes with ``locale.getpreferredencoding(False)`` —
cp936/GBK on zh-CN Windows.  Modern cross-platform children (git, python,
node, uv, docker, gh, …) write UTF-8 regardless of the ANSI codepage, so one
byte that is illegal in GBK (real-world log: "UnicodeDecodeError: 'gbk' codec
can't decode byte 0xae") raises inside CPython's daemon ``_readerthread``
(``subprocess.py: buffer.append(fh.read())``), is printed only via
``threading.excepthook`` ("Exception in thread Thread-N (_readerthread)"),
and leaves ``result.stdout is None`` — the caller never sees an exception.
First surfaced when the session-start workspace snapshot
(``agent/coding_context.py::_git`` running ``git log -3`` over a repo with
Chinese commit subjects) died exactly this way right after the first
conversation turn.

Fix (P-051): every text-mode subprocess pipe in shipped code pins
``errors="replace"`` so a bad byte can never kill the reader thread, and
UTF-8-by-contract children additionally pin ``encoding="utf-8"`` so the text
is decoded correctly rather than as locale mojibake.  Windows-native tools
that emit the OEM/ANSI codepage (tasklist, taskkill, netstat, where) keep
locale decoding (no ``encoding=``) plus ``errors="replace"``.

The behavioral test proves upstream's shared probe runner (which ``coding_context._git``
uses since v0.23) survives hostile bytes; the static test keeps the ``errors=`` pin
on every text-mode call in shipped code.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Bytes illegal in BOTH cp936/GBK and UTF-8, followed by UTF-8 CJK whose UTF-8
# trail bytes (e.g. 0xAE in 实) are exactly what kills a GBK reader thread.
# Built via bytes([...]) so the source stays pure ASCII (hex escapes get
# mangled by file-write pipelines).
_CHILD_SCRIPT = (
    "import sys; "
    "sys.stdout.buffer.write(bytes([0xFF, 0xFE, 0x81, 0x30, 0x20]) "
    "+ '实现'.encode('utf-8') + bytes([0x0A])); "
    "sys.stdout.buffer.flush()"
)


def test_bounded_probe_decodes_utf8_and_survives_hostile_bytes():
    """``coding_context._git`` now goes through upstream's ``bounded_git_probe`` →
    ``bounded_probe_run`` (v0.23). That shared runner pins ``encoding="utf-8"`` +
    ``errors="replace"``; prove a child emitting hostile bytes + UTF-8 CJK survives it."""
    from hermes_cli import _subprocess_compat

    result = _subprocess_compat.bounded_probe_run([sys.executable, "-c", _CHILD_SCRIPT], timeout=30)

    assert result is not None and result.returncode == 0
    assert "实现" in result.stdout  # CJK survived; the illegal bytes were replaced, not raised


_SHIPPED_EXCLUDES = ("tests/", "website/", "apps/", "optional-skills/", "skills/", "cn_plugin_mirror/",
                     "evals/", "scripts/", "docker/", "nix/")
_SUBPROCESS_FUNCS = {"run", "Popen", "call", "check_call", "check_output"}


def test_text_mode_subprocess_calls_pin_errors():
    """[CN-fork] P-051 invariant: every text-mode ``subprocess`` call in shipped code passes
    ``errors=`` so one undecodable byte can never kill CPython's ``_readerthread``.
    Upstream's footgun gate only requires ``encoding=``; this keeps the stricter fork rule
    across upstream syncs."""
    import ast
    import subprocess

    root = Path(__file__).resolve().parents[1]
    listed = subprocess.run(["git", "ls-files", "*.py"], cwd=root, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=False).stdout.split()
    offenders = []
    for rel in listed:
        if rel.startswith(_SHIPPED_EXCLUDES):
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in _SUBPROCESS_FUNCS or not isinstance(node.func.value, ast.Name):
                continue
            if node.func.value.id not in ("subprocess", "_subprocess", "sp"):
                continue
            names = {kw.arg for kw in node.keywords}
            if None in names:  # **kwargs splat: the dict carries the pins
                continue
            text_mode = "encoding" in names or any(
                kw.arg in ("text", "universal_newlines") and isinstance(kw.value, ast.Constant) and kw.value.value
                for kw in node.keywords)
            if text_mode and "errors" not in names:
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, "text-mode subprocess calls without errors=: " + ", ".join(offenders)
