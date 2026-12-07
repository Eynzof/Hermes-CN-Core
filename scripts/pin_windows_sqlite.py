"""Swap the build interpreter's sqlite3.dll for a pinned, hash-checked release.

The Windows runtime is built with actions/setup-python's CPython 3.14, whose
``DLLs\\sqlite3.dll`` is SQLite 3.50.4 -- inside the range hit by the WAL-reset
corruption bug (https://sqlite.org/wal.html#walresetbug, Core #181).
``_sqlite3.pyd`` loads that DLL by name, and PyInstaller bundles it from the
same directory, so replacing it before the build makes the pinned release the
shipped copy. The official sqlite.org DLL enables FTS3/4/5, RTREE and math
functions; scripts/smoke_runtime_sqlite.py verifies that in the frozen binary.

Usage: python scripts/pin_windows_sqlite.py [--record PATH] [--dll-dir DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

SQLITE_VERSION = "3.54.1"
SQLITE_ZIP = "sqlite-dll-win-x64-3540100.zip"
SQLITE_URL = f"https://sqlite.org/2026/{SQLITE_ZIP}"
SQLITE_SIZE = 1450919
# SHA3-256 published on https://sqlite.org/download.html
SQLITE_SHA3_256 = "c2d09c8babb9399277055c057c97a53f1ffd7c5f11d0c1f2118ffdfa39f2daa4"


def verify_archive(data: bytes) -> None:
    if len(data) != SQLITE_SIZE:
        raise SystemExit(f"{SQLITE_ZIP}: size {len(data)} != {SQLITE_SIZE}")
    actual = hashlib.sha3_256(data).hexdigest()
    if actual != SQLITE_SHA3_256:
        raise SystemExit(f"{SQLITE_ZIP}: SHA3-256 {actual} != {SQLITE_SHA3_256}")


def extract_dll(data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read("sqlite3.dll")


def fresh_interpreter_version() -> str:
    return subprocess.run(
        [sys.executable, "-c", "import sqlite3; print(sqlite3.sqlite_version)"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.base_prefix) / "DLLs")
    parser.add_argument("--record", type=Path)
    args = parser.parse_args(argv)

    target = args.dll_dir / "sqlite3.dll"
    if not target.is_file():
        raise SystemExit(f"{target} not found: this interpreter does not load SQLite from a DLL")
    before = fresh_interpreter_version()

    with urllib.request.urlopen(SQLITE_URL, timeout=120) as response:
        data = response.read()
    verify_archive(data)
    dll = extract_dll(data)
    target.write_bytes(dll)

    after = fresh_interpreter_version()
    if after != SQLITE_VERSION:
        raise SystemExit(f"interpreter still reports SQLite {after} after replacing {target}")
    print(f"Pinned {target}: SQLite {before} -> {after}")
    if args.record:
        args.record.parent.mkdir(parents=True, exist_ok=True)
        args.record.write_text(json.dumps({
            "version": SQLITE_VERSION, "source": SQLITE_URL, "sha3_256": SQLITE_SHA3_256,
            "dll": str(target), "dll_sha256": hashlib.sha256(dll).hexdigest(), "replaced": before,
        }, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
