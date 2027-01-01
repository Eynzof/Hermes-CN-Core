import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.scripts.test_bundle_glibc_floor import write_elf


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "audit_linux_glibc.py"


def run_audit(root, output, *options):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), "--output", str(output), *options],
        cwd=root.parent, capture_output=True, text=True, check=False,
    )


def test_elf_gate_reads_requirements_across_extracted_payload(tmp_path):
    root = tmp_path / "squashfs-root"
    versions = {
        "AppRun": "2.9",
        "opt/app/lib/liba.so": "2.3.4",
        "usr/lib/libb.so.2": "2.35",
        "opt/app/resources/native/addon.node": "2.39",
        "opt/app/helpers/worker": "2.35.1",
    }
    for relative, version in versions.items():
        write_elf(root / relative, {"libc.so.6": [f"GLIBC_{version}", "GLIBC_2.2.5", "GLIBC_PRIVATE"],
                                    "libstdc++.so.6": ["GLIBCXX_3.4.30"]})
    (root / "linker.so").write_text("INPUT(libc.so.6)")
    write_elf(root / "static", {})
    write_elf(root / "packed.so", {"libc.so.6": ["GLIBC_ABI_DT_RELR"]})

    output = tmp_path / "reports" / "glibc.json"
    result = run_audit(root, output)
    assert result.returncode != 0 and "GLIBC_2.39" in result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["elfCount"] == len(versions) + 2
    assert report["maxGlibc"] == "2.35"
    assert report["highestRequiredGlibc"] == "2.39"
    assert {item["path"]: item["requiredGlibc"] for item in report["violations"]} == {
        "opt/app/resources/native/addon.node": "2.39", "opt/app/helpers/worker": "2.35.1", "packed.so": "2.36",
    }
    result = run_audit(root, output, "--max-glibc", "2.39")
    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["violations"] == []


@pytest.mark.parametrize("corrupt", [False, True])
def test_empty_or_uninspectable_payload_fails_closed(tmp_path, corrupt):
    if corrupt:
        (tmp_path / "binary").write_bytes(b"\x7fELF")
    output = tmp_path / "glibc.json"
    assert run_audit(tmp_path, output).returncode != 0
    assert json.loads(output.read_text(encoding="utf-8"))["errors"]


def test_recovery_uses_the_elf_reader_beside_the_audit(tmp_path, monkeypatch):
    # A regular package in the recovered checkout can shadow the sparse
    # checkout's namespace package, even when the latter comes first.
    old_scripts = tmp_path / "scripts"
    old_scripts.mkdir()
    (old_scripts / "__init__.py").write_text('raise ImportError("wrong checkout")\n')
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    root = tmp_path / "payload"
    write_elf(root / "binary", {"libc.so.6": ["GLIBC_2.35"]})
    result = run_audit(root, tmp_path / "report.json")
    assert result.returncode == 0, result.stderr
