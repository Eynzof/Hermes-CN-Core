#!/usr/bin/env bash
# Build a pinned SQLite as libsqlite3.so.0 for the Linux frozen runtime.
#
# The Linux runtime is built on ubuntu-22.04 (oldest supported glibc), whose
# system libsqlite3 is 3.37.2 -- inside the range hit by the WAL-reset
# corruption bug (https://sqlite.org/wal.html#walresetbug, Core #181).
# PyInstaller bundles whatever libsqlite3.so.0 the dynamic loader resolves,
# so putting this build first on LD_LIBRARY_PATH makes it the shipped copy.
# Compile options mirror the Windows/macOS Python builds: the user's state.db
# relies on FTS5 (incl. the trigram tokenizer), and FTS3/4, RTREE and math
# functions must keep working for existing databases.
set -euo pipefail

out_dir="${1:?usage: build_linux_sqlite.sh OUT_DIR}"
SQLITE_VERSION=3.54.1
SQLITE_TARBALL=sqlite-autoconf-3540100.tar.gz
SQLITE_URL="https://sqlite.org/2026/${SQLITE_TARBALL}"
# SHA3-256 published on https://sqlite.org/download.html
SQLITE_SHA3_256=b6ced585c750916b1052667239a12c25a7ff34e7f06e1e6e01ecb0427657d9c4

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
curl --fail --location --silent --show-error --retry 3 -o "$work/$SQLITE_TARBALL" "$SQLITE_URL"
python3 - "$work/$SQLITE_TARBALL" "$SQLITE_SHA3_256" <<'PY'
import hashlib, sys
path, expected = sys.argv[1], sys.argv[2]
with open(path, "rb") as fh:
    actual = hashlib.file_digest(fh, "sha3_256").hexdigest() if hasattr(hashlib, "file_digest") else hashlib.sha3_256(fh.read()).hexdigest()
if actual != expected:
    sys.exit(f"SQLite tarball SHA3-256 mismatch: {actual} != {expected}")
PY
tar -xzf "$work/$SQLITE_TARBALL" -C "$work"
src="$work/sqlite-autoconf-3540100"

mkdir -p "$out_dir"
gcc -O2 -fPIC -shared -Wl,-soname,libsqlite3.so.0 \
  -DSQLITE_THREADSAFE=1 \
  -DSQLITE_ENABLE_FTS3 -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS4 \
  -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_GEOPOLY \
  -DSQLITE_ENABLE_MATH_FUNCTIONS -DSQLITE_ENABLE_DBSTAT_VTAB \
  -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_UNLOCK_NOTIFY \
  -DSQLITE_DEFAULT_WAL_SYNCHRONOUS=1 \
  "$src/sqlite3.c" -o "$out_dir/libsqlite3.so.0" -lm -ldl -lpthread
cat > "$out_dir/build-record.json" <<JSON
{"version": "$SQLITE_VERSION", "source": "$SQLITE_URL", "sha3_256": "$SQLITE_SHA3_256"}
JSON
echo "Built SQLite $SQLITE_VERSION into $out_dir/libsqlite3.so.0"
