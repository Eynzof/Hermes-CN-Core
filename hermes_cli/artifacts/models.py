"""Core data types, validation, MIME detection, and HTML metadata extraction for artifacts."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

ArtifactKind = Literal[
    "page",
    "markdown",
    "slides",
    "files",
    "svg",
    "code",
    "image",
    "pdf",
    "link",
]
ArtifactSource = Literal["published", "auto"]

ARTIFACT_KINDS: tuple[str, ...] = (
    "page",
    "markdown",
    "slides",
    "files",
    "svg",
    "code",
    "image",
    "pdf",
    "link",
)
ARTIFACT_KIND_SET: frozenset[str] = frozenset(ARTIFACT_KINDS)
ARTIFACT_SOURCES: frozenset[str] = frozenset(("published", "auto"))

DEFAULT_ENTRY_FILES: dict[str, str] = {
    "page": "index.html",
    "markdown": "doc.md",
    "slides": "slides.md",
    "files": "asset.json",
    "svg": "graphic.svg",
    "code": "snippet.txt",
    "image": "image.png",
    "pdf": "document.pdf",
    "link": "link.txt",
}

LANGUAGE_EXTENSIONS: dict[str, str] = {
    "python": ".py",
    "py": ".py",
    "typescript": ".ts",
    "ts": ".ts",
    "tsx": ".tsx",
    "javascript": ".js",
    "js": ".js",
    "jsx": ".jsx",
    "rust": ".rs",
    "rs": ".rs",
    "go": ".go",
    "golang": ".go",
    "json": ".json",
    "yaml": ".yaml",
    "yml": ".yaml",
    "toml": ".toml",
    "sql": ".sql",
    "html": ".html",
    "css": ".css",
    "scss": ".scss",
    "bash": ".sh",
    "sh": ".sh",
    "zsh": ".sh",
    "shell": ".sh",
    "powershell": ".ps1",
    "ps1": ".ps1",
    "markdown": ".md",
    "md": ".md",
    "c": ".c",
    "cpp": ".cpp",
    "c++": ".cpp",
    "java": ".java",
    "kotlin": ".kt",
    "swift": ".swift",
    "ruby": ".rb",
    "php": ".php",
    "xml": ".xml",
    "svg": ".svg",
}

EXPLICIT_MIME_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".svg": "image/svg+xml",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".jsx": "text/javascript",
    ".json": "application/json",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
    ".toml": "application/toml",
    ".xml": "application/xml",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".py": "text/x-python",
    ".rs": "text/x-rust",
    ".go": "text/x-go",
    ".sql": "application/sql",
    ".sh": "text/x-shellscript",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".zip": "application/zip",
}

TEXT_MIME_EXACT: frozenset[str] = frozenset(
    {
        "application/json",
        "application/javascript",
        "application/xml",
        "application/x-yaml",
        "application/toml",
        "application/sql",
        "image/svg+xml",
    }
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


class ArtifactError(Exception):
    """Base error for artifact storage and routing operations."""


class ArtifactNotFoundError(ArtifactError):
    """Raised when an artifact slug, version, or file does not exist."""


class ArtifactVersionConflictError(ArtifactError):
    """Raised when optimistic lock ``base_version`` does not match ``current_version``."""

    def __init__(self, current_version: int, message: str = "version conflict") -> None:
        super().__init__(message)
        self.current_version = current_version


class ArtifactEditConflictError(ArtifactError):
    """Raised when a targeted edit fails uniqueness or text requirements (HTTP 422)."""


class ArtifactPathError(ArtifactError):
    """Raised when a relative file path attempts traversal or crosses a boundary (HTTP 403)."""


class ArtifactValidationError(ArtifactError):
    """Raised when caller input fails schema or business validation (HTTP 400)."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with ``Z`` suffix."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def generate_published_slug() -> str:
    """Generate a 12-hex-character slug for a newly published artifact."""
    return secrets.token_hex(6)


def generate_auto_slug(seed: str) -> str:
    """Generate a deterministic ``auto-<12hex>`` slug from *seed*."""
    return f"auto-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


def validate_slug(slug: str) -> str:
    """Validate and normalize an artifact slug."""
    cleaned = (slug or "").strip().lower()
    if not cleaned or not _SLUG_RE.fullmatch(cleaned):
        raise ArtifactValidationError(
            "slug must match ^[a-z0-9][a-z0-9_-]{0,127}$"
        )
    return cleaned


def validate_kind(kind: str) -> ArtifactKind:
    """Validate an artifact kind against the frozen contract enum."""
    cleaned = (kind or "").strip().lower()
    if cleaned not in ARTIFACT_KIND_SET:
        raise ArtifactValidationError(f"unsupported artifact kind: {kind!r}")
    return cast(ArtifactKind, cleaned)


def validate_source(source: str) -> ArtifactSource:
    """Validate an artifact source against the frozen contract enum."""
    cleaned = (source or "").strip().lower()
    if cleaned not in ARTIFACT_SOURCES:
        raise ArtifactValidationError(f"unsupported artifact source: {source!r}")
    return cast(ArtifactSource, cleaned)


def default_entry_file(kind: str, language: str | None = None) -> str:
    """Return the default entry relative path for *kind* and optional *language*."""
    if kind == "code" and language:
        ext = LANGUAGE_EXTENSIONS.get(language.strip().lower())
        if ext:
            return f"snippet{ext}"
    return DEFAULT_ENTRY_FILES.get(kind, "index.html")


def validate_rel_path(path: str) -> str:
    """Validate a POSIX relative file path inside an artifact version directory.

    Rejects empty paths, NUL bytes, backslashes, leading slashes, Windows drive
    prefixes, and ``.`` / ``..`` path segments.
    """
    if not isinstance(path, str):
        raise ArtifactPathError("file path must be a string")
    raw = path.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise ArtifactPathError("invalid file path")
    if raw.startswith("/") or _DRIVE_PREFIX_RE.match(raw):
        raise ArtifactPathError("absolute file paths are not allowed")
    segments = raw.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise ArtifactPathError("path traversal segment is not allowed")
    return str(PurePosixPath(*segments))


def guess_mime_type(path: str) -> str:
    """Return a clean MIME type (without charset parameter) for *path*."""
    suffix = Path(path).suffix.lower()
    if suffix in EXPLICIT_MIME_TYPES:
        return EXPLICIT_MIME_TYPES[suffix]
    guessed, _encoding = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def content_type_header(mime_type: str) -> str:
    """Return an HTTP Content-Type header value with UTF-8 charset for text types."""
    if mime_type.startswith("text/") or mime_type in (
        "application/json",
        "application/javascript",
        "image/svg+xml",
    ):
        if "charset=" not in mime_type.lower():
            return f"{mime_type}; charset=utf-8"
    return mime_type


def is_text_mime(mime_type: str) -> bool:
    """Return True when *mime_type* represents UTF-8 textual content."""
    base = mime_type.split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in TEXT_MIME_EXACT


class _MetaSearchParser(HTMLParser):
    """Extract ``<meta name='hermes:search'>`` or ``<meta name='claude:search'>`` content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hermes_search: str | None = None
        self.claude_search: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        name = attr_map.get("name", "").strip().lower()
        content = " ".join(attr_map.get("content", "").split())
        if not content:
            return
        if name == "hermes:search" and self.hermes_search is None:
            self.hermes_search = content
        elif name == "claude:search" and self.claude_search is None:
            self.claude_search = content


def extract_html_search_summary(html_text: str) -> str | None:
    """Extract search summary from HTML ``hermes:search`` or ``claude:search`` meta tags."""
    if not html_text:
        return None
    parser = _MetaSearchParser()
    parser.feed(html_text)
    parser.close()
    return parser.hermes_search or parser.claude_search


@dataclass(frozen=True)
class ArtifactFileEntry:
    path: str
    mime_type: str
    size_bytes: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class ArtifactVersionSummary:
    version: int
    label: str | None
    entry_file: str
    file_count: int
    size_bytes: int
    sha256: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "label": self.label,
            "entry_file": self.entry_file,
            "file_count": self.file_count,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "created_at": self.created_at,
        }
