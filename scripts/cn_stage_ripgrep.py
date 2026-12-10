#!/usr/bin/env python3
"""[CN-fork] P-117: put PM's pinned ripgrep into the frozen runtime payload.

The frozen runtime cannot install PM packages, so file search would depend on a system ``rg``. Downloads
the artifact ``pm/lock.json`` pins for the target, checks its sha256 and stages the binary with its licenses
as ``<internal>/ripgrep/``, where ``tools.file_operations_search._bundled_rg`` finds it.

Usage: python scripts/cn_stage_ripgrep.py <internal dir> <target, e.g. win32-x64>
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
LICENSES = {"COPYING", "LICENSE-MIT", "UNLICENSE"}


def artifact(target: str) -> dict:
    lock = json.loads((ROOT / "pm" / "lock.json").read_text(encoding="utf-8-sig"))
    return lock.get("packages", lock)["ripgrep"]["artifacts"][target]


def stage(data: bytes, sha256: str, dest: Path, target: str) -> Path:
    if hashlib.sha256(data).hexdigest() != sha256:
        raise SystemExit("ripgrep archive does not match the sha256 in pm/lock.json")
    binary = "rg.exe" if target.startswith("win32") else "rg"
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = {PurePosixPath(n).name: archive.read(n) for n in archive.namelist()
                       if PurePosixPath(n).name in LICENSES | {binary}}
    else:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            members = {PurePosixPath(m.name).name: archive.extractfile(m).read() for m in archive.getmembers()
                       if m.isfile() and PurePosixPath(m.name).name in LICENSES | {binary}}
    if binary not in members or not LICENSES & set(members):
        raise SystemExit(f"ripgrep archive is missing {binary} or its licenses")
    dest.mkdir(parents=True, exist_ok=True)
    for name, content in members.items():
        (dest / name).write_bytes(content)
    (dest / binary).chmod(0o755)
    return dest / binary


def main() -> int:
    internal, target = Path(sys.argv[1]), sys.argv[2]
    pin = artifact(target)
    with urllib.request.urlopen(pin["url"], timeout=120) as response:
        data = response.read()
    print(f"staged {stage(data, pin['sha256'], internal / 'ripgrep', target)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
