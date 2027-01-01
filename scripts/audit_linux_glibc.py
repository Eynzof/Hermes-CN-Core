"""Audit GLIBC requirements across a frozen runtime or extracted Linux package."""
import argparse
import json
import os
import re
import runpy
import stat
import struct
from pathlib import Path

# A recovered tag's regular scripts package can shadow a sparse checkout's
# namespace package. Always use the reader shipped with this audit.
_reader = runpy.run_path(str(Path(__file__).resolve().parent / "bundles" / "glibc_floor.py"))
parse_need = _reader["parse_need"]
version_needs = _reader["version_needs"]


def required_glibc(names: set[str]) -> tuple[int, ...] | None:
    # Share the ELF reader and ABI markers, but apply one ceiling to the entire
    # payload, including the GPU engine paths exempted by the upstream app.
    versions = []
    for name in names:
        parsed = parse_need(name)
        if parsed and parsed[0] == "GLIBC":
            versions.append(parsed[1])
    return max(versions, default=None)


def audit(root: Path, max_glibc: str) -> dict:
    count = 0
    highest = None
    errors = []
    violations = []
    limit = tuple(int(part) for part in max_glibc.split("."))
    limit += (0,) * (3 - len(limit))

    def record_error(error: OSError) -> None:
        errors.append(str(error))

    for directory, dirs, names in os.walk(root, onerror=record_error):
        dirs.sort()
        for name in sorted(names):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            try:
                # Check by magic, including extensionless helpers. Never follow
                # package symlinks into the build host.
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue
                needs = version_needs(path)
            except (OSError, ValueError, IndexError, OverflowError, struct.error) as exc:
                errors.append(f"{relative}: {exc}")
                continue
            if needs is None:
                continue
            count += 1
            required = required_glibc(needs)
            if required is None:
                continue
            if highest is None or required > highest:
                highest = required
            if required > limit:
                violations.append({"path": relative, "requiredGlibc": ".".join(map(str, required))})
    if not count and not errors:
        errors.append(f"No ELF files found under {root}")
    return {
        "elfCount": count, "maxGlibc": max_glibc,
        "highestRequiredGlibc": ".".join(map(str, highest)) if highest else None,
        "violations": violations, "errors": errors,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-glibc", default="2.35", help="Highest allowed GLIBC requirement (default: 2.35)")
    args = parser.parse_args()
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", args.max_glibc):
        parser.error("--max-glibc must be a version such as 2.35")
    report = audit(args.root.resolve(), args.max_glibc)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report) + "\n", encoding="utf-8")
    print(f"ELF files: {report['elfCount']}; highest required GLIBC: {report['highestRequiredGlibc']}")
    failures = [
        f"{item['path']}: GLIBC_{item['requiredGlibc']} exceeds {args.max_glibc}"
        for item in report["violations"]
    ]
    failures.extend(report["errors"])
    if failures:
        summary = f"{len(failures)} GLIBC audit failures, see {args.output}"
        raise SystemExit("\n".join([summary, *failures[:10]]))


if __name__ == "__main__":
    main()
