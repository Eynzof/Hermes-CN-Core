#!/usr/bin/env bash
set -euo pipefail

skip_node_smoke=0
positional=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-node-smoke)
      skip_node_smoke=1
      shift
      ;;
    --)
      shift
      positional+=("$@")
      break
      ;;
    *)
      positional+=("$1")
      shift
      ;;
  esac
done

runtime_dir="${positional[0]:?usage: scripts/sign_macos_runtime_payload.sh [--skip-node-smoke] <runtime-dir>}"
runtime_dir="${runtime_dir%/}"
identity="${APPLE_SIGNING_IDENTITY:-}"

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
entitlements_file="$script_dir/macos-runtime.entitlements.plist"
node_entitlements="$script_dir/macos-node.entitlements.plist"

if [[ ! -d "$runtime_dir" ]]; then
  echo "macOS runtime payload not found: $runtime_dir" >&2
  exit 1
fi

if [[ ! -f "$entitlements_file" ]]; then
  echo "macOS runtime entitlements not found: $entitlements_file" >&2
  exit 1
fi

if [[ -z "$identity" ]]; then
  identity="$(
    security find-identity -v -p codesigning 2>/dev/null \
      | sed -n 's/.*"\(Developer ID Application:[^"]*\)".*/\1/p' \
      | head -n 1
  )"
fi

if [[ -z "$identity" ]]; then
  echo "APPLE_SIGNING_IDENTITY is empty and no Developer ID Application identity was found" >&2
  exit 1
fi

sign_args=(--force --sign "$identity")
if [[ "$identity" != "-" ]]; then
  sign_args+=(--timestamp --options runtime)
fi

is_macho() {
  file "$1" | grep -q 'Mach-O'
}

inside_framework() {
  [[ "$1" == *".framework/"* ]]
}

find_main_runtime_binary() {
  local basename_candidate="$runtime_dir/$(basename "$runtime_dir")"
  if [[ -f "$basename_candidate" ]] && is_macho "$basename_candidate"; then
    printf '%s\n' "$basename_candidate"
    return 0
  fi

  local candidate
  for candidate in "$runtime_dir"/hermes-agent-cn-runtime-darwin-*; do
    if [[ -f "$candidate" ]] && is_macho "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done

  return 1
}

main_binary="$(find_main_runtime_binary || true)"
if [[ -z "$main_binary" ]]; then
  echo "macOS runtime main executable not found under: $runtime_dir" >&2
  exit 1
fi
node_binary="$runtime_dir/node/bin/node"
if [[ ! -f "$node_binary" || ! -x "$node_binary" || -L "$node_binary" ]] || ! is_macho "$node_binary"; then
  echo "Missing bundled Node executable: $node_binary" >&2
  exit 1
fi

detect_verify_jobs() {
  local ncpu=4
  if command -v sysctl >/dev/null 2>&1; then
    ncpu="$(sysctl -n hw.ncpu 2>/dev/null || echo 4)"
  fi
  if [[ "$ncpu" -gt 8 ]]; then
    ncpu=8
  elif [[ "$ncpu" -lt 1 ]]; then
    ncpu=1
  fi
  printf '%s\n' "$ncpu"
}

sign_path() {
  local path="$1"
  local path_sign_args=("${sign_args[@]}")
  if [[ "$path" == "$main_binary" ]]; then
    # Python 3.14's _ctypes uses libffi closures. On macOS 13, a hardened
    # runtime without this entitlement can spin in ffi_closure_alloc before
    # argparse reaches even `dashboard --help`. Entitlements belong on the
    # loading executable; bundled dylibs/frameworks should not receive them.
    path_sign_args+=(--entitlements "$entitlements_file")
  elif [[ "$path" == "$node_binary" ]]; then
    # Exercise V8 under the hardened runtime with a local diagnostic identity.
    if [[ "$identity" == "-" ]]; then
      path_sign_args+=(--options runtime)
    fi
    path_sign_args+=(--entitlements "$node_entitlements")
  fi
  codesign "${path_sign_args[@]}" "$path"
}

echo "Signing macOS runtime payload with identity: $identity"
echo "Runtime payload: $runtime_dir"
echo "Runtime main executable: $main_binary"
echo "Entitlements: $entitlements_file"

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

all_machos="$tmp_dir/all_machos.nul"
leaf_machos="$tmp_dir/leaf_machos.nul"

# Single-pass Mach-O inventory: when using system /usr/bin/file, filter by
# 4-byte Mach-O magic in Python (avoiding thousands of `file` forks on .py/.js
# files) and confirm ambiguous 0xCAFEBABE hits via a single batch `file` call.
# When a mock `file` is earlier on PATH (unit tests), defer to `is_macho`.
file_bin="$(command -v file || true)"
if [[ "$file_bin" == "/usr/bin/file" ]]; then
  python3 - "$runtime_dir" "$all_machos" <<'PY'
import os
import struct
import subprocess
import sys

root, out_path = sys.argv[1], sys.argv[2]
MACHO_THIN = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
}
MACHO_FAT = {
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}

confirmed = []
ambiguous = []
for dirpath, _dirnames, filenames in os.walk(root):
    for name in filenames:
        full = os.path.join(dirpath, name)
        if os.path.islink(full):
            continue
        try:
            with open(full, "rb") as fh:
                head = fh.read(8)
        except OSError:
            continue
        if len(head) < 4:
            continue
        magic = head[:4]
        if magic in MACHO_THIN:
            confirmed.append(full)
        elif magic in MACHO_FAT and len(head) >= 8:
            nfat = struct.unpack(">I", head[4:8])[0]
            if 1 <= nfat <= 32:
                ambiguous.append(full)

if ambiguous:
    proc = subprocess.run(["file", "-b", "--", *ambiguous], capture_output=True, text=True, check=True)
    for item, desc in zip(ambiguous, proc.stdout.splitlines()):
        if "Mach-O" in desc:
            confirmed.append(item)

confirmed.sort()
with open(out_path, "wb") as out:
    for item in confirmed:
        out.write(item.encode("utf-8") + b"\0")
PY
else
  : > "$all_machos"
  while IFS= read -r -d '' path; do
    if is_macho "$path"; then
      printf '%s\0' "$path" >> "$all_machos"
    fi
  done < <(find "$runtime_dir" -type f -print0)
fi

# Separate independent leaf non-framework Mach-O files (signed with bounded
# concurrency) from entitled executables (signed explicitly after frameworks).
: > "$leaf_machos"
leaf_count=0
while IFS= read -r -d '' path; do
  if inside_framework "$path"; then
    continue
  fi
  if [[ "$path" == "$main_binary" || "$path" == "$node_binary" ]]; then
    continue
  fi
  printf '%s\0' "$path" >> "$leaf_machos"
  leaf_count=$((leaf_count + 1))
done < "$all_machos"

sign_jobs="${HERMES_CODESIGN_JOBS:-4}"
if [[ "$leaf_count" -gt 0 ]]; then
  xargs -0 -P "$sign_jobs" -n 1 codesign "${sign_args[@]}" < "$leaf_machos"
fi

framework_count=0
while IFS= read -r -d '' framework; do
  sign_path "$framework"
  framework_count=$((framework_count + 1))
done < <(find "$runtime_dir" -type d -name '*.framework' -print0 | sort -z -r)

# Sign entitled executables last (inside-out order).
sign_path "$node_binary"
sign_path "$main_binary"
macho_count=$((leaf_count + 2))

echo "Signed $macho_count non-framework Mach-O files (leaf_jobs=$sign_jobs)."
echo "Signed $framework_count framework bundles."

# Verify every framework and every Mach-O file (signature + exact entitlements)
# in bounded parallel threads inside a single Python process.
verify_jobs="$(detect_verify_jobs)"
frameworks_list="$tmp_dir/frameworks.nul"
find "$runtime_dir" -type d -name '*.framework' -print0 | sort -z > "$frameworks_list"

python3 - "$frameworks_list" "$all_machos" "$main_binary" "$node_binary" "$entitlements_file" "$node_entitlements" "$verify_jobs" <<'PY'
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import plistlib
import subprocess
import sys

frameworks_file, machos_file, main_bin, node_bin, main_ent_path, node_ent_path, jobs_raw = sys.argv[1:8]
max_workers = max(1, int(jobs_raw))

main_expected = plistlib.loads(Path(main_ent_path).read_bytes())
node_expected = plistlib.loads(Path(node_ent_path).read_bytes())


def read_nul(path: str) -> list[str]:
    raw = Path(path).read_bytes()
    return [entry.decode("utf-8") for entry in raw.split(b"\0") if entry]


def verify_one(target: str) -> None:
    verify_proc = subprocess.run(
        ["codesign", "--verify", "--strict", "--verbose=2", target],
        capture_output=True,
        text=True,
    )
    if verify_proc.returncode != 0:
        raise RuntimeError(
            f"codesign verify failed on {target}: {verify_proc.stderr.strip() or verify_proc.stdout.strip()}"
        )
    ent_proc = subprocess.run(
        ["codesign", "-d", "--entitlements", "-", "--xml", target],
        capture_output=True,
    )
    actual = ent_proc.stdout.strip()
    if target == node_bin:
        expected = node_expected
    elif target == main_bin:
        expected = main_expected
    else:
        if actual:
            raise RuntimeError(f"Unexpected entitlements on {target}")
        return

    if not actual or plistlib.loads(actual) != expected:
        raise RuntimeError(f"Incorrect entitlements on {target}")


targets = read_nul(frameworks_file) + read_nul(machos_file)
errors = []
with ThreadPoolExecutor(max_workers=max_workers) as pool:
    futures = {pool.submit(verify_one, item): item for item in targets}
    for future in as_completed(futures):
        try:
            future.result()
        except Exception as exc:
            errors.append(str(exc))

if errors:
    for err in sorted(errors):
        print(err, file=sys.stderr)
    sys.exit(1)
PY

if [[ "$skip_node_smoke" -eq 0 ]]; then
  # --version does not start V8. Exercise the signed executable and its launchers.
  "$node_binary" <<'JS'
const assert = require('node:assert/strict')
const crypto = require('node:crypto')
let count = 0
for (let i = 0; i < 1_000_000; i++) count += 1
assert.equal(count, 1_000_000)
assert.match('Hermes-42', /^Hermes-\d+$/)
assert.equal(Buffer.from('48', 'hex').toString(), 'H')
assert.equal(crypto.createHash('sha256').update('abc').digest('hex'),
  'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
// A WebAssembly function returning i32.const 42.
const wasm = Buffer.from('0061736d010000000105016000017f030201000707010372756e00000a06010400412a0b', 'hex')
assert.equal(new WebAssembly.Instance(new WebAssembly.Module(wasm)).exports.run(), 42)
JS
  node_bin_dir="$(cd "$runtime_dir/node/bin" && pwd)"
  PATH="$node_bin_dir" "$node_bin_dir/npm" --version
  PATH="$node_bin_dir" "$node_bin_dir/npx" --version
fi

echo "macOS runtime payload signing verification passed."
