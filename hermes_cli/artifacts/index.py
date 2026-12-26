"""Independent SQLite WAL + FTS5 index for Hermes artifacts (``<HERMES_HOME>/artifacts/index.db``).

Never touches ``state.db``. Can be deleted or rebuilt at any time from disk
``manifest.json`` files and a read-only scan of ``state.db``.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from hermes_cli.sqlite_safe_read import connect_tracked

from .models import ARTIFACT_KIND_SET, utc_now_iso

_log = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS artifacts (
    slug TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    icon TEXT,
    summary TEXT,
    project TEXT,
    session_id TEXT,
    session_title TEXT,
    profile TEXT,
    entry_file TEXT NOT NULL,
    file_path TEXT,
    url TEXT,
    language TEXT,
    content_hash TEXT,
    current_version INTEGER NOT NULL DEFAULT 1,
    version_count INTEGER NOT NULL DEFAULT 1,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    file_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    search_body TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_artifacts_updated ON artifacts(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_kind ON artifacts(kind);
CREATE INDEX IF NOT EXISTS idx_artifacts_source ON artifacts(source);
CREATE INDEX IF NOT EXISTS idx_artifacts_project ON artifacts(project);
CREATE INDEX IF NOT EXISTS idx_artifacts_session ON artifacts(session_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_auto_dedup ON artifacts(source, session_id, content_hash);

CREATE TABLE IF NOT EXISTS artifact_versions (
    slug TEXT NOT NULL REFERENCES artifacts(slug) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    label TEXT,
    entry_file TEXT NOT NULL,
    file_count INTEGER NOT NULL DEFAULT 1,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    files_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (slug, version)
);

CREATE TABLE IF NOT EXISTS scan_cursors (
    cursor_key TEXT PRIMARY KEY,
    last_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE VIRTUAL TABLE IF NOT EXISTS artifacts_fts USING fts5(
    slug UNINDEXED,
    title,
    summary,
    project,
    session_title,
    search_body,
    tokenize='unicode61'
);
"""

_SUMMARY_COLUMNS = (
    "slug",
    "title",
    "kind",
    "source",
    "icon",
    "summary",
    "project",
    "session_id",
    "session_title",
    "profile",
    "entry_file",
    "file_path",
    "url",
    "language",
    "current_version",
    "version_count",
    "size_bytes",
    "file_count",
    "created_at",
    "updated_at",
)

_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_\u3400-\u9fff\uf900-\ufaff]+")


def _fts_query_string(raw: str) -> str:
    """Convert raw user search text into a safe FTS5 MATCH expression."""
    tokens = _FTS_TOKEN_RE.findall(raw.strip())
    if not tokens:
        return ""
    quoted = [f'"{tok}"*' if tok.isascii() and len(tok) >= 2 else f'"{tok}"' for tok in tokens[:12]]
    return " AND ".join(quoted)


def _cjk_bigrams(text: str) -> str:
    """Append CJK bigrams so FTS5 unicode61 matches Chinese sub-phrases reliably."""
    if not text or not _CJK_RE.search(text):
        return text
    grams: list[str] = []
    run: list[str] = []
    for ch in text:
        if _CJK_RE.match(ch):
            run.append(ch)
        else:
            if run:
                grams.extend(_expand_cjk_run(run))
                run = []
    if run:
        grams.extend(_expand_cjk_run(run))
    if not grams:
        return text
    return f"{text}\n{' '.join(grams)}"


def _expand_cjk_run(run: list[str]) -> list[str]:
    out = list(run)
    for idx in range(len(run) - 1):
        out.append(run[idx] + run[idx + 1])
    return out


def _row_to_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {col: row[col] for col in _SUMMARY_COLUMNS}


class ArtifactIndex:
    """SQLite WAL + FTS5 index backing search, filtering, and scan cursors."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _remove_corrupt_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.db_path}{suffix}")
            try:
                target.unlink(missing_ok=True)
            except OSError:
                _log.debug("could not unlink corrupt index file %s", target, exc_info=True)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = connect_tracked(self.db_path, tracking_path=self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(_SCHEMA_SQL)
        return conn

    def open_or_recover(self) -> tuple[sqlite3.Connection, bool]:
        """Open ``index.db``, recreating it cleanly if corrupt. Returns ``(conn, recovered)``."""
        try:
            conn = self._connect()
            conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()
            return conn, False
        except sqlite3.DatabaseError:
            _log.warning("Artifact index %s is corrupt; recreating", self.db_path, exc_info=True)
            self._remove_corrupt_files()
            return self._connect(), True

    def reset(self) -> None:
        """Drop and recreate all rows for a clean full rebuild."""
        conn, _ = self.open_or_recover()
        try:
            with conn:
                conn.execute("DELETE FROM artifacts_fts")
                conn.execute("DELETE FROM artifact_versions")
                conn.execute("DELETE FROM artifacts")
                conn.execute("DELETE FROM scan_cursors")
        finally:
            conn.close()

    def upsert_artifact(
        self,
        summary: dict[str, Any],
        versions: list[dict[str, Any]],
        *,
        search_body: str = "",
        content_hash: str | None = None,
    ) -> None:
        """Insert or update an artifact row, its versions, and its FTS5 entry."""
        conn, _ = self.open_or_recover()
        try:
            with conn:
                self._upsert_in_conn(conn, summary, versions, search_body=search_body, content_hash=content_hash)
        finally:
            conn.close()

    def _upsert_in_conn(
        self,
        conn: sqlite3.Connection,
        summary: dict[str, Any],
        versions: list[dict[str, Any]],
        *,
        search_body: str = "",
        content_hash: str | None = None,
    ) -> None:
        slug = summary["slug"]
        clipped_body = (search_body or "")[:65536]
        conn.execute(
            """
            INSERT INTO artifacts (
                slug, title, kind, source, icon, summary, project,
                session_id, session_title, profile, entry_file, file_path, url,
                language, content_hash, current_version, version_count,
                size_bytes, file_count, created_at, updated_at, search_body
            ) VALUES (
                :slug, :title, :kind, :source, :icon, :summary, :project,
                :session_id, :session_title, :profile, :entry_file, :file_path, :url,
                :language, :content_hash, :current_version, :version_count,
                :size_bytes, :file_count, :created_at, :updated_at, :search_body
            )
            ON CONFLICT(slug) DO UPDATE SET
                title=excluded.title,
                kind=excluded.kind,
                source=excluded.source,
                icon=excluded.icon,
                summary=excluded.summary,
                project=excluded.project,
                session_id=excluded.session_id,
                session_title=excluded.session_title,
                profile=excluded.profile,
                entry_file=excluded.entry_file,
                file_path=excluded.file_path,
                url=excluded.url,
                language=excluded.language,
                content_hash=COALESCE(excluded.content_hash, artifacts.content_hash),
                current_version=excluded.current_version,
                version_count=excluded.version_count,
                size_bytes=excluded.size_bytes,
                file_count=excluded.file_count,
                updated_at=excluded.updated_at,
                search_body=excluded.search_body
            """,
            {**summary, "content_hash": content_hash, "search_body": clipped_body},
        )
        conn.execute("DELETE FROM artifact_versions WHERE slug = ?", (slug,))
        for ver in versions:
            files_list = ver.get("files", [])
            conn.execute(
                """
                INSERT INTO artifact_versions (
                    slug, version, label, entry_file, file_count, size_bytes,
                    sha256, created_at, files_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    int(ver["version"]),
                    ver.get("label"),
                    ver["entry_file"],
                    int(ver["file_count"]),
                    int(ver["size_bytes"]),
                    ver["sha256"],
                    ver["created_at"],
                    json.dumps(files_list, ensure_ascii=False),
                ),
            )
        conn.execute("DELETE FROM artifacts_fts WHERE slug = ?", (slug,))
        indexed_body = _cjk_bigrams(
            " ".join(
                part
                for part in (
                    summary.get("title") or "",
                    summary.get("summary") or "",
                    summary.get("project") or "",
                    summary.get("session_title") or "",
                    clipped_body,
                )
                if part
            )
        )
        conn.execute(
            """
            INSERT INTO artifacts_fts (slug, title, summary, project, session_title, search_body)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                slug,
                summary.get("title") or "",
                summary.get("summary") or "",
                summary.get("project") or "",
                summary.get("session_title") or "",
                indexed_body,
            ),
        )

    def delete_artifact(self, slug: str) -> bool:
        """Delete an artifact from all index tables. Returns True if a row existed."""
        conn, _ = self.open_or_recover()
        try:
            with conn:
                conn.execute("DELETE FROM artifacts_fts WHERE slug = ?", (slug,))
                conn.execute("DELETE FROM artifact_versions WHERE slug = ?", (slug,))
                cur = conn.execute("DELETE FROM artifacts WHERE slug = ?", (slug,))
                return cur.rowcount > 0
        finally:
            conn.close()

    def get_artifact(self, slug: str) -> dict[str, Any] | None:
        """Return full ``ArtifactDetail`` dict from index, or None if missing."""
        conn, _ = self.open_or_recover()
        try:
            row = conn.execute("SELECT * FROM artifacts WHERE slug = ?", (slug,)).fetchone()
            if row is None:
                return None
            summary = _row_to_summary(row)
            ver_rows = conn.execute(
                "SELECT * FROM artifact_versions WHERE slug = ? ORDER BY version ASC",
                (slug,),
            ).fetchall()
            versions: list[dict[str, Any]] = []
            current_files: list[dict[str, Any]] = []
            for vrow in ver_rows:
                versions.append(
                    {
                        "version": vrow["version"],
                        "label": vrow["label"],
                        "entry_file": vrow["entry_file"],
                        "file_count": vrow["file_count"],
                        "size_bytes": vrow["size_bytes"],
                        "sha256": vrow["sha256"],
                        "created_at": vrow["created_at"],
                    }
                )
                if vrow["version"] == summary["current_version"]:
                    try:
                        current_files = json.loads(vrow["files_json"] or "[]")
                    except json.JSONDecodeError:
                        current_files = []
            return {**summary, "versions": versions, "current_files": current_files}
        finally:
            conn.close()

    def find_auto_dedup(self, session_id: str, content_hash: str) -> str | None:
        """Return existing slug for an idempotent ``source='auto'`` publish, or None."""
        conn, _ = self.open_or_recover()
        try:
            row = conn.execute(
                """
                SELECT slug FROM artifacts
                WHERE source = 'auto' AND session_id = ? AND content_hash = ?
                LIMIT 1
                """,
                (session_id, content_hash),
            ).fetchone()
            return str(row["slug"]) if row is not None else None
        finally:
            conn.close()

    def get_cursor(self, cursor_key: str) -> tuple[int, str | None, dict[str, Any]]:
        """Read ``(last_message_id, updated_at, meta)`` for *cursor_key*."""
        conn, _ = self.open_or_recover()
        try:
            row = conn.execute(
                "SELECT last_message_id, updated_at, meta_json FROM scan_cursors WHERE cursor_key = ?",
                (cursor_key,),
            ).fetchone()
            if row is None:
                return 0, None, {}
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            return int(row["last_message_id"]), row["updated_at"], meta
        finally:
            conn.close()

    def set_cursor(self, cursor_key: str, last_message_id: int, meta: dict[str, Any] | None = None) -> str:
        """Persist scan cursor position and return the UTC timestamp written."""
        now = utc_now_iso()
        conn, _ = self.open_or_recover()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO scan_cursors (cursor_key, last_message_id, updated_at, meta_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(cursor_key) DO UPDATE SET
                        last_message_id=excluded.last_message_id,
                        updated_at=excluded.updated_at,
                        meta_json=excluded.meta_json
                    """,
                    (cursor_key, int(last_message_id), now, json.dumps(meta or {}, ensure_ascii=False)),
                )
            return now
        finally:
            conn.close()

    def _build_query_clauses(
        self,
        *,
        q: str | None,
        kinds: list[str] | None,
        source: str | None,
        project: str | None,
        session_id: str | None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source and source != "all":
            clauses.append("a.source = ?")
            params.append(source)
        if project:
            clauses.append("a.project = ?")
            params.append(project)
        if session_id:
            clauses.append("a.session_id = ?")
            params.append(session_id)
        if kinds:
            valid = [k for k in kinds if k in ARTIFACT_KIND_SET]
            if valid:
                placeholders = ",".join("?" for _ in valid)
                clauses.append(f"a.kind IN ({placeholders})")
                params.extend(valid)
            else:
                clauses.append("1 = 0")
        if q and q.strip():
            raw_q = q.strip()
            fts_q = _fts_query_string(raw_q)
            like_pat = f"%{raw_q.lower()}%"
            if fts_q:
                clauses.append(
                    "(a.slug IN (SELECT slug FROM artifacts_fts WHERE artifacts_fts MATCH ?) "
                    "OR LOWER(a.title) LIKE ? OR LOWER(COALESCE(a.summary, '')) LIKE ? "
                    "OR LOWER(COALESCE(a.search_body, '')) LIKE ?)"
                )
                params.extend([fts_q, like_pat, like_pat, like_pat])
            else:
                clauses.append(
                    "(LOWER(a.title) LIKE ? OR LOWER(COALESCE(a.summary, '')) LIKE ? "
                    "OR LOWER(COALESCE(a.search_body, '')) LIKE ?)"
                )
                params.extend([like_pat, like_pat, like_pat])
        return clauses, params

    def list_artifacts(
        self,
        *,
        q: str | None = None,
        kinds: list[str] | None = None,
        source: str | None = None,
        project: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query artifacts with FTS5 search, faceted counts, and pagination."""
        clamped_limit = max(1, min(int(limit), 200))
        clamped_offset = max(0, int(offset))
        conn, _ = self.open_or_recover()
        try:
            clauses, params = self._build_query_clauses(
                q=q, kinds=kinds, source=source, project=project, session_id=session_id
            )
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM artifacts a {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0

            rows = conn.execute(
                f"""
                SELECT a.* FROM artifacts a
                {where_sql}
                ORDER BY a.updated_at DESC, a.slug ASC
                LIMIT ? OFFSET ?
                """,
                [*params, clamped_limit, clamped_offset],
            ).fetchall()
            items = [_row_to_summary(row) for row in rows]

            # Faceted kind counts ignore the active `kinds` filter so UI pills keep their counts.
            facet_clauses, facet_params = self._build_query_clauses(
                q=q, kinds=None, source=source, project=project, session_id=session_id
            )
            facet_where = f"WHERE {' AND '.join(facet_clauses)}" if facet_clauses else ""
            kind_rows = conn.execute(
                f"SELECT a.kind, COUNT(*) AS cnt FROM artifacts a {facet_where} GROUP BY a.kind",
                facet_params,
            ).fetchall()
            counts_by_kind = {str(r["kind"]): int(r["cnt"]) for r in kind_rows}

            proj_rows = conn.execute(
                "SELECT DISTINCT project FROM artifacts WHERE project IS NOT NULL AND project != '' ORDER BY project ASC"
            ).fetchall()
            projects = [str(r["project"]) for r in proj_rows]

            cursor_row = conn.execute(
                "SELECT MAX(updated_at) AS ts FROM scan_cursors"
            ).fetchone()
            indexed_at = str(cursor_row["ts"]) if cursor_row and cursor_row["ts"] else None

            return {
                "items": items,
                "total": total,
                "projects": projects,
                "counts_by_kind": counts_by_kind,
                "indexed_at": indexed_at,
            }
        finally:
            conn.close()
