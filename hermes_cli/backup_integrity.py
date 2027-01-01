"""Archive inspection and SQLite integrity verification for backups and restores.

A store file is verified by its store admin, any other database here.
"""

import sqlite3
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from persistence.core.admin import AdminUnsupported
from persistence_assembly import open_store_admin
from sqlite_support import read_only_db_uri

from hermes_cli.archive_safe import archive_parts_or_empty
from hermes_cli.backup_sqlite import _close_quietly
from hermes_cli.home_data_layout import INSTALLATION_SHARED_FILES
from hermes_cli.sqlite_safe_read import connect_tracked, has_live_connection, read_header_bytes_preopen


# The database files the storage backend owns, by the names they keep in backups and snapshots: each profile's
# state.db and the root shared-state.db. Their copies, checks and restores go through the store admin.
_STORE_FILE_NAMES = frozenset({"state.db", *INSTALLATION_SHARED_FILES})


def _is_store_file(path: Path) -> bool:
    """Whether *path* names a file the storage backend owns, as given or once resolved."""
    return path.name in _STORE_FILE_NAMES or path.resolve().name in _STORE_FILE_NAMES


def _query_ro_sqlite(path: Path, fn):
    """Run ``fn(conn)`` on a read-only connection to *path*; return ``(value, None)`` or ``(None, exc)``."""
    conn = None
    try:
        conn = connect_tracked(read_only_db_uri(path), uri=True, timeout=1.0, tracking_path=path)
        return fn(conn), None
    except Exception as exc:
        return None, exc
    finally:
        _close_quietly(conn)


# --- SQLite integrity verification ---

SQLITE_HEADER = b"SQLite format 3\0"
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
SQLITE_JOURNAL_SUFFIXES = ("-wal", "-shm", "-journal")
SQLITE_SIDECAR_SUFFIXES = tuple(ext + tail for ext in SQLITE_SUFFIXES for tail in SQLITE_JOURNAL_SUFFIXES)


def is_sqlite_database(path: Path) -> bool:
    """Use names for known databases and the lock-safe probe for other regular files.

    A tracked connection prevents a raw probe. Its presence is itself evidence of a database.
    """
    if path.name.lower().endswith(SQLITE_SUFFIXES):
        return True
    header = read_header_bytes_preopen(path, length=len(SQLITE_HEADER))
    return header == SQLITE_HEADER or (header is None and has_live_connection(path))


def is_sqlite_sidecar(path: Path) -> bool:
    """Leave e.g. a user's travel-journal alone unless its sibling is actually SQLite."""
    name = path.name.lower()
    if not name.endswith(SQLITE_JOURNAL_SUFFIXES):
        return False
    if name.endswith(SQLITE_SIDECAR_SUFFIXES):
        return True
    stem = path.name.rpartition("-")[0]
    if not stem:
        return False
    main = path.with_name(stem)
    return not main.is_symlink() and main.is_file() and is_sqlite_database(main)


try:  # zipfile already imports lzma (free); it is absent only from Pythons built without liblzma
    import lzma
    _LZMA_ERRORS: tuple[type[BaseException], ...] = (lzma.LZMAError,)
except ImportError:  # pragma: no cover
    _LZMA_ERRORS = ()

# What reading a member's data raises when the archive itself is bad (a bzip2 bad stream and a
# media read error are OSError, caught alongside): bad deflate stream, bad CRC, truncated stream.
_ZIP_MEMBER_READ_ERRORS: tuple[type[BaseException], ...] = (
    zipfile.BadZipFile, zlib.error, EOFError, *_LZMA_ERRORS)

@dataclass(frozen=True)
class ArchiveCheck:
    errors: list[str]
    databases: frozenset[str]
    sidecars: frozenset[str]

    def without_sidecars(self, members: list[str]) -> list[str]:
        return [name for name in members if name not in self.sidecars]


def _find_corrupt_members(zf: zipfile.ZipFile, members: list[str]) -> ArchiveCheck:
    """Check CRCs before publication. Detect nonstandard SQLite names in the same streaming pass.

    Read through EOF, including for multi-GB files. Unlike testzip(), report every broken
    member and handle decompression errors. Sidecars can precede their main file in the ZIP.
    """
    errors: dict[str, str] = {}
    databases: set[str] = set()
    for member in members:
        try:
            with zf.open(member) as src:
                if src.read(len(SQLITE_HEADER)) == SQLITE_HEADER:
                    databases.add(member)
                while src.read(1 << 20):
                    pass
        except (OSError, *_ZIP_MEMBER_READ_ERRORS) as exc:
            errors[member] = f"{member}: {exc}"
    paths = {archive_parts_or_empty(name) for name in databases} - {()}
    sidecars = frozenset(name for name in members if name.lower().endswith(SQLITE_JOURNAL_SUFFIXES)
                         and archive_parts_or_empty(name.rpartition("-")[0]) in paths)
    return ArchiveCheck([error for name, error in errors.items() if name not in sidecars],
                        frozenset(databases), sidecars)


# Above this size ``PRAGMA integrity_check`` (walks every b-tree page — minutes of pegged CPU on a
# 30 GB state.db, reading as a hung ``hermes update``) is replaced by the O(1) header+schema probe.
# Default ceiling above which ``PRAGMA integrity_check`` is skipped in favour of the (O(1)) header +
# structural probe. Sessions databases in the tens of GB are normal for heavy users, so the size-unbounded
# check is never an acceptable default on the update path. See #70553.
DEFAULT_INTEGRITY_CHECK_MAX_BYTES = 2 << 30  # 2 GiB


def verify_sqlite_integrity(
    path: Path, *, check_header: bool = True, run_pragma: bool = True,
    max_bytes: int = DEFAULT_INTEGRITY_CHECK_MAX_BYTES) -> dict:
    """Verify a SQLite database: existence + minimum size, header magic, then a read-only
    ``PRAGMA integrity_check`` (or a cheap structural probe above ``max_bytes``). A store file is
    verified by its store admin, which runs every one of those checks."""
    def _done(message: str, valid: bool = False, size: Optional[int] = None) -> dict:
        return {"valid": valid, "message": message, "size": size}
    if _is_store_file(path):
        admin = open_store_admin(path)
        if isinstance(admin, AdminUnsupported):
            return _done(f"{admin.capability} is unsupported by the {admin.backend_kind} storage backend")
        return admin.verify_file(path, max_bytes=max_bytes)
    try:
        st = path.stat()
    except FileNotFoundError:
        return _done(f"not found: {path}")
    except OSError as exc:
        return _done(f"cannot stat: {exc}")
    size = st.st_size
    if size < 100:  # SQLite minimum viable size (header + 1 page)
        return _done(f"too small ({size} bytes) to be a valid SQLite database", size=size)
    if check_header:
        # Refused when a live connection exists (close() would cancel this process's POSIX locks
        # — see sqlite_safe_read); verification targets offline snapshots/backup artifacts anyway.
        head = read_header_bytes_preopen(path, length=len(SQLITE_HEADER))
        if head is None:
            return _done("cannot read header", size=size)
        if head != SQLITE_HEADER:
            return _done(f"missing SQLite header magic (got {head[:16].hex()!r})", size=size)
    if max_bytes > 0 and size > max_bytes:
        # O(1) probe: the header check caught the zeroed signature; reading sqlite_master + page
        # geometry catches malformed-schema and truncated-header-page classes without a data walk.
        _, exc = _query_ro_sqlite(path, lambda c: (
            c.execute("PRAGMA schema_version").fetchone(),
            c.execute("SELECT count(*) FROM sqlite_master").fetchone()))
        if exc is not None:
            kind = "failed" if isinstance(exc, sqlite3.DatabaseError) else "error"
            return _done(f"schema probe {kind}: {exc}", size=size)
        return _done(
            f"size {size:,} bytes exceeds max_bytes {max_bytes:,}; "
            "skipped PRAGMA integrity_check (header + schema probe passed)",
            valid=True, size=size)
    if run_pragma:
        rows, exc = _query_ro_sqlite(
            path, lambda c: [str(r[0]) for r in c.execute("PRAGMA integrity_check")])
        if exc is not None:
            kind = "cannot open database" if isinstance(exc, sqlite3.DatabaseError) else "integrity check error"
            return _done(f"{kind}: {exc}", size=size)
        if rows == ["ok"]:
            return _done("integrity check passed", valid=True, size=size)
        return _done(f"integrity check failed: {'; '.join(rows[:5])}", size=size)
    return _done("header check passed", valid=True, size=size)
