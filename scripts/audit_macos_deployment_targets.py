"""Record actual Mach-O deployment requirements without rewriting binaries."""
import argparse
import json
import re
import subprocess
from pathlib import Path

MACHO_MAGIC = {
    b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",
}


def parse_minimums(load_commands: str) -> list[str]:
    versions = set()
    for block in re.split(r"Load command \d+", load_commands):
        if "LC_BUILD_VERSION" in block:
            match = re.search(r"\bminos\s+([\d.]+)", block)
        elif "LC_VERSION_MIN_MACOSX" in block:
            match = re.search(r"\bversion\s+([\d.]+)", block)
        else:
            continue
        if match:
            versions.add(match.group(1))
    return sorted(versions, key=version_key)


def parse_rpaths(load_commands: str) -> list[str]:
    paths = set()
    for block in re.split(r"Load command \d+", load_commands):
        if not re.search(r"^\s*cmd\s+LC_RPATH\s*$", block, re.MULTILINE):
            continue
        match = re.search(r"^\s*path\s+(.+?)\s+\(offset \d+\)\s*$", block, re.MULTILINE)
        if match:
            paths.add(match.group(1))
    return sorted(paths)


def is_macho(header: bytes) -> bool:
    magic = header[:4]
    if magic == b"\xca\xfe\xba\xbe":
        # Java class files use the same magic but encode a version here.
        return len(header) == 8 and 1 <= int.from_bytes(header[4:8], "big") <= 32
    return magic in MACHO_MAGIC


def version_key(version: str) -> tuple[int, ...]:
    parts = tuple(int(part) for part in version.split("."))
    return parts + (0,) * (3 - len(parts))


def inspect(path: Path, *command: str) -> str:
    return subprocess.run(
        [*command, str(path)], capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=60,
    ).stdout


def audit(root: Path, *, required_arch: str | None = None, forbid_dylib_prefix: tuple[str, ...] = ()) -> dict:
    files = []
    violations = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            if not is_macho(stream.read(8)):
                continue
        relative = str(path.relative_to(root))
        load_commands = inspect(path, "otool", "-arch", "all", "-l")
        item = {"path": relative, "minimumMacOSVersions": parse_minimums(load_commands)}
        if required_arch:
            archs = inspect(path, "lipo", "-archs").split()
            item["architectures"] = archs
            if required_arch not in archs:
                violations.append(f"{relative}: missing {required_arch} slice (found: {', '.join(archs)})")
        if forbid_dylib_prefix:
            # An @rpath dependency can resolve into a build-host directory
            # without showing an absolute path in the linked library list.
            for rpath in parse_rpaths(load_commands):
                if (rpath + "/").startswith(forbid_dylib_prefix):
                    violations.append(f"{relative}: forbidden rpath {rpath}")
            # The unindented headers name the inspected file, often under /Users/.
            links = inspect(path, "otool", "-arch", "all", "-L")
            libraries = {line.strip().partition(" (compatibility version ")[0]
                         for line in links.splitlines() if line[:1].isspace()}
            for library in sorted(libraries):
                if library.startswith(forbid_dylib_prefix):
                    violations.append(f"{relative}: forbidden dylib {library}")
        files.append(item)
    versions = [version for item in files for version in item["minimumMacOSVersions"]]
    if not versions:
        raise SystemExit(f"No Mach-O deployment targets found under {root}")
    highest = max(versions, key=version_key)
    report = {
        "maximumDeclaredMinimumMacOS": highest,
        "requiresOldestSystemAcceptance": True,
        "highestRequirementFiles": [item["path"] for item in files if highest in item["minimumMacOSVersions"]],
        "files": files,
    }
    if required_arch or forbid_dylib_prefix:
        report["violations"] = violations
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--max-minimum", help="Fail when a packaged binary needs a newer macOS")
    parser.add_argument("--required-arch", choices=["x86_64", "arm64"], help="Require this slice in every Mach-O")
    parser.add_argument("--forbid-dylib-prefix", action="append", default=[], metavar="PREFIX",
                        help="Reject linked libraries and LC_RPATH entries under this host path (repeatable)")
    args = parser.parse_args()
    report = audit(args.runtime, required_arch=args.required_arch, forbid_dylib_prefix=tuple(args.forbid_dylib_prefix))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Mach-O files: {len(report['files'])}; maximum declared minimum macOS: {report['maximumDeclaredMinimumMacOS']}")
    print("This metadata is not proof of execution on the oldest supported system.")
    if report.get("violations"):
        raise SystemExit("\n".join(report["violations"]))
    if args.max_minimum and version_key(report["maximumDeclaredMinimumMacOS"]) > version_key(args.max_minimum):
        raise SystemExit(f"Packaged binary requires macOS {report['maximumDeclaredMinimumMacOS']}, above declared minimum {args.max_minimum}")


if __name__ == "__main__":
    main()
