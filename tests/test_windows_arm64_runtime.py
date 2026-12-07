"""Release wiring for the optional Windows arm64 runtime (docs/windows-arm64-runtime.md)."""
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "release-runtime.yml").read_text()


def test_arm64_job_is_native_and_optional():
    entry = WORKFLOW.split("- runner: windows-11-arm", 1)[1].split("- runner:", 1)[0]
    assert "platform: win32" in entry and "arch: arm64" in entry
    assert "optional: true" in entry
    assert "continue-on-error: ${{ matrix.optional == true }}" in WORKFLOW
    assert 'win32-arm64)  pkg="node-v$ver-win-arm64"' in WORKFLOW


def test_release_set_keeps_four_required_targets():
    verify = WORKFLOW.split("Verify complete signed release set", 1)[1]
    assert 'expected = {("win32", "x64"), ("darwin", "arm64"), ("darwin", "x64"), ("linux", "x64")}' in verify
    assert 'optional = {("win32", "arm64")}' in verify


def test_arm64_never_bundles_ctranslate2():
    before = WORKFLOW.split("speech_collect=()", 1)[1].split("pyinstaller --noconfirm", 1)[0]
    assert '!= "win32-arm64"' in before
    args = WORKFLOW.split("pyinstaller --noconfirm", 1)[1].split("hermes_cli/main.py", 1)[0]
    assert "--collect-all ctranslate2" not in args
    assert '"${speech_collect[@]}"' in args
    assert "scripts/smoke_runtime_voice_win_arm64.py" in WORKFLOW
    assert (ROOT / "scripts" / "smoke_runtime_voice_win_arm64.py").is_file()


def test_windows_sqlite_pin_has_arm64_archive():
    pin = runpy.run_path(str(ROOT / "scripts" / "pin_windows_sqlite.py"), run_name="pin_windows_sqlite")
    name, size, _ = pin["SQLITE_ARCHIVES"]["arm64"]
    assert name == "sqlite-dll-win-arm64-3540100.zip"
    with pytest.raises(SystemExit, match="size"):
        pin["verify_archive"](b"short", "arm64")
    with pytest.raises(SystemExit, match="SHA3-256"):
        pin["verify_archive"](b"x" * size, "arm64")
    assert '--arch "${{ matrix.arch }}"' in WORKFLOW


def test_arm64_leaves_out_mem0_and_its_grpc_chain():
    install = WORKFLOW.split('== "win32-arm64" ]]; then', 1)[1].split("uv sync --locked", 1)[0]
    for pkg in ("mem0ai", "qdrant-client", "grpcio"):
        assert pkg in install
    assert "GRPC_BUILD_WITH_BORING_SSL_ASM" not in WORKFLOW
    args = WORKFLOW.split("pyinstaller --noconfirm", 1)[1].split("hermes_cli/main.py", 1)[0]
    assert "--collect-submodules mem0 " not in args and "--copy-metadata mem0ai" not in args
    assert '"${mem0_collect[@]}"' in args
    assert 'if m == "mem0" and os.environ.get("RUNTIME_TARGET") == "win32-arm64"' in WORKFLOW
    assert "supermemory $mem0_dist ddgs" in WORKFLOW
