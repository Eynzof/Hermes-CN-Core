import json
import subprocess
import sys

import pytest

from scripts import audit_macos_deployment_targets as macos
from scripts.audit_macos_deployment_targets import parse_minimums, version_key


def test_macho_minimums_ignore_sdk_and_dylib_compatibility_versions():
    output = """
Load command 1
          cmd LC_BUILD_VERSION
        minos 14.0
          sdk 26.0
Load command 2
          cmd LC_ID_DYLIB
current version 26.0.0
Load command 3
          cmd LC_VERSION_MIN_MACOSX
      version 10.15
          sdk 15.0
"""
    assert parse_minimums(output) == ["10.15", "14.0"]


def test_equivalent_version_precision_does_not_raise_os_floor():
    assert version_key("14.0") == version_key("14.0.0")
    assert version_key("14.1") > version_key("14.0")


def test_audit_gates_are_opt_in_and_check_every_slice(tmp_path, monkeypatch):
    root = tmp_path / "payload"
    lib = root / "nested" / "module.so"
    lib.parent.mkdir(parents=True)
    lib.write_bytes(b"\xcf\xfa\xed\xfe")
    (root / "runtime").write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x02")
    (root / "Example.class").write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x3d")
    (root / "plain.dylib").write_text("not a Mach-O")
    calls = []

    def inspect(command, **kwargs):
        calls.append(command)
        *tool, path = command
        if tool == ["otool", "-arch", "all", "-l"]:
            data = "Load command 0\ncmd LC_BUILD_VERSION\nminos 14.0"
        elif tool == ["lipo", "-archs"]:
            data = "arm64" if path == str(lib) else "arm64 x86_64"
        else:
            assert tool == ["otool", "-arch", "all", "-L"]
            data = "/Users/build/runtime (architecture x86_64):\n\t@rpath/lib.dylib\n"
            if path == str(lib):
                data += "\t/opt/homebrew/lib/Bad Lib.dylib (compatibility version 1.0.0, current version 1.1.0)\n"
        return subprocess.CompletedProcess(command, 0, stdout=data)

    monkeypatch.setattr(subprocess, "run", inspect)
    previous = macos.audit(root)
    assert len(calls) == 2
    assert all(set(item) == {"path", "minimumMacOSVersions"} for item in previous["files"])
    assert "violations" not in previous
    assert not macos.audit(root, required_arch="arm64")["violations"]

    output = tmp_path / "audit.json"
    monkeypatch.setattr(sys, "argv", [
        "audit", str(root), "--output", str(output), "--required-arch", "x86_64",
        "--forbid-dylib-prefix", "/Users/", "--forbid-dylib-prefix", "/opt/homebrew/",
    ])
    with pytest.raises(SystemExit, match="module.so") as failure:
        macos.main()
    assert "x86_64" in str(failure.value) and "/opt/homebrew/" in str(failure.value)
    report = json.loads(output.read_text(encoding="utf-8"))
    assert len(report["violations"]) == 2
    assert all("module.so" in message for message in report["violations"])
    assert report["maximumDeclaredMinimumMacOS"] == "14.0"


@pytest.mark.parametrize("rpath", ["@loader_path/../lib", "@executable_path/lib", "/opt/homebrew/lib",
                                  "/Users/build/Shared Libraries", "/usr/local"])
def test_rpath_dependent_library_checks_search_paths_in_all_slices(tmp_path, monkeypatch, rpath):
    root = tmp_path / "payload"
    root.mkdir()
    (root / "helper").write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x02")
    commands = []

    def inspect(path, *command):
        commands.append(command)
        if command[-1] == "-L":
            return "helper:\n\t@rpath/libfoo.dylib (compatibility version 1.0.0, current version 1.0.0)\n"
        return f"""helper (architecture x86_64):
Load command 0
          cmd LC_BUILD_VERSION
        minos 14.0
Load command 1
          cmd LC_RPATH
      cmdsize 32
         path @loader_path/lib (offset 12)
helper (architecture arm64):
Load command 0
          cmd LC_RPATH
      cmdsize 48
         path {rpath} (offset 12)
"""

    monkeypatch.setattr(macos, "inspect", inspect)
    report = macos.audit(root, forbid_dylib_prefix=("/opt/homebrew/", "/Users/", "/usr/local/"))
    expected = [] if rpath.startswith("@") else [f"helper: forbidden rpath {rpath}"]
    assert report["violations"] == expected
    assert commands.count(("otool", "-arch", "all", "-l")) == 1
