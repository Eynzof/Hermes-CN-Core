"""Swap the build interpreter's sqlite3.dll for a pinned, hash-checked release.

The Windows runtime is built with actions/setup-python's CPython 3.14, whose
``DLLs\\sqlite3.dll`` is SQLite 3.50.4 -- inside the range hit by the WAL-reset
corruption bug (https://sqlite.org/wal.html#walresetbug, Core #181).
``_sqlite3.pyd`` loads that DLL by name, and PyInstaller bundles it from the
same directory, so replacing it before the build makes the pinned release the
shipped copy. The official sqlite.org DLL enables FTS3/4/5, RTREE and math
functions; scripts/smoke_runtime_sqlite.py verifies that in the frozen binary.

Usage: python scripts/pin_windows_sqlite.py [--arch x64|arm64] [--record PATH] [--dll-dir DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import platform
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

SQLITE_VERSION = "3.54.1"
# Size and SHA3-256 as published on https://sqlite.org/download.html
SQLITE_ARCHIVES = {
    "x64": ("sqlite-dll-win-x64-3540100.zip", 1450919,
            "c2d09c8babb9399277055c057c97a53f1ffd7c5f11d0c1f2118ffdfa39f2daa4"),
    "arm64": ("sqlite-dll-win-arm64-3540100.zip", 1095550,
              "58a563f64ba4c5df34c3ce667175678e2c1df503b264cd600200eb37aa334201"),
}
SQLITE_ZIP, SQLITE_SIZE, SQLITE_SHA3_256 = SQLITE_ARCHIVES["x64"]
SQLITE_URL = f"https://sqlite.org/2026/{SQLITE_ZIP}"


def host_arch() -> str:
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"


def verify_archive(data: bytes, arch: str = "x64") -> None:
    name, size, sha3 = SQLITE_ARCHIVES[arch]
    if len(data) != size:
        raise SystemExit(f"{name}: size {len(data)} != {size}")
    actual = hashlib.sha3_256(data).hexdigest()
    if actual != sha3:
        raise SystemExit(f"{name}: SHA3-256 {actual} != {sha3}")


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
    parser.add_argument("--arch", choices=sorted(SQLITE_ARCHIVES), default=host_arch(),
                        help="DLL architecture; must match the interpreter (default: this host)")
    args = parser.parse_args(argv)
    if args.arch != host_arch():
        raise SystemExit(f"--arch {args.arch} does not match this interpreter ({host_arch()})")
    zip_name, _, sha3 = SQLITE_ARCHIVES[args.arch]
    url = f"https://sqlite.org/2026/{zip_name}"

    target = args.dll_dir / "sqlite3.dll"
    if not target.is_file():
        raise SystemExit(f"{target} not found: this interpreter does not load SQLite from a DLL")
    before = fresh_interpreter_version()

    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    verify_archive(data, args.arch)
    dll = extract_dll(data)
    target.write_bytes(dll)

    after = fresh_interpreter_version()
    if after != SQLITE_VERSION:
        raise SystemExit(f"interpreter still reports SQLite {after} after replacing {target}")
    print(f"Pinned {target}: SQLite {before} -> {after}")
    if args.record:
        args.record.parent.mkdir(parents=True, exist_ok=True)
        args.record.write_text(json.dumps({
            "version": SQLITE_VERSION, "arch": args.arch, "source": url, "sha3_256": sha3,
            "dll": str(target), "dll_sha256": hashlib.sha256(dll).hexdigest(), "replaced": before,
        }, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
