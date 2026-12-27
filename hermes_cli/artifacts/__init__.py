"""Dual-track artifact library storage, versioning, FTS5 indexing, and Track 1 scanner.

Modules:
  - ``models``: frozen enums/dataclasses, path/slug validation, MIME, kind inference, HTML meta
  - ``events``: canonical artifact WS event payload formatting and gateway broadcast helper
  - ``index``: independent SQLite WAL + FTS5 index (``<HERMES_HOME>/artifacts/index.db``)
  - ``store``: disk-truth manifest/version storage, optimistic locking, Deko-style ``edit_version``
  - ``scanner``: read-only bilingual incremental scanner over ``state.db``
"""

from .events import ARTIFACT_EVENTS, artifact_event_payload, emit_artifact_event
from .index import ArtifactIndex
from .models import (
    ARTIFACT_KINDS,
    ARTIFACT_SOURCES,
    AUTO_SUMMARY_KINDS,
    DEFAULT_ENTRY_FILES,
    ArtifactEditConflictError,
    ArtifactError,
    ArtifactFileEntry,
    ArtifactKind,
    ArtifactNotFoundError,
    ArtifactPathError,
    ArtifactSource,
    ArtifactValidationError,
    ArtifactVersionConflictError,
    ArtifactVersionSummary,
    content_type_header,
    extract_auto_summary,
    extract_html_search_summary,
    guess_mime_type,
    infer_artifact_kind,
    validate_kind,
    validate_rel_path,
    validate_slug,
    validate_source,
)
from .scanner import scan_state_db
from .store import ArtifactStore

__all__ = [
    "ARTIFACT_EVENTS",
    "ARTIFACT_KINDS",
    "ARTIFACT_SOURCES",
    "AUTO_SUMMARY_KINDS",
    "DEFAULT_ENTRY_FILES",
    "ArtifactEditConflictError",
    "ArtifactError",
    "ArtifactFileEntry",
    "ArtifactIndex",
    "ArtifactKind",
    "ArtifactNotFoundError",
    "ArtifactPathError",
    "ArtifactSource",
    "ArtifactStore",
    "ArtifactValidationError",
    "ArtifactVersionConflictError",
    "ArtifactVersionSummary",
    "artifact_event_payload",
    "content_type_header",
    "emit_artifact_event",
    "extract_auto_summary",
    "extract_html_search_summary",
    "guess_mime_type",
    "infer_artifact_kind",
    "scan_state_db",
    "validate_kind",
    "validate_rel_path",
    "validate_slug",
    "validate_source",
]
