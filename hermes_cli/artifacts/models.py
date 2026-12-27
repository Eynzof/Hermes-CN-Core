"""Core data types, validation, MIME detection, and HTML metadata extraction for artifacts."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import secrets
from collections.abc import Sequence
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


_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico"})
_MARKDOWN_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".mdx"})
_HTML_EXTENSIONS: frozenset[str] = frozenset({".html", ".htm"})
_FILES_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".docx",
        ".xlsx",
        ".pptx",
        ".doc",
        ".xls",
        ".ppt",
        ".csv",
        ".tsv",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".7z",
        ".rar",
        ".mp3",
        ".wav",
        ".ogg",
        ".m4a",
        ".flac",
        ".mp4",
        ".webm",
        ".mov",
        ".avi",
    }
)
_CODE_EXTENSION_LANGUAGES: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".sql": "sql",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "zsh",
    ".ps1": "powershell",
    ".css": "css",
    ".scss": "scss",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
    ".java": "java",
    ".kt": "kotlin",
    ".swift": "swift",
    ".rb": "ruby",
    ".php": "php",
    ".xml": "xml",
}


def _select_primary_filename(entry_file: str | None, file_names: Sequence[str] | None) -> str | None:
    if entry_file and entry_file.strip():
        return entry_file.strip()
    cleaned = [name.strip() for name in (file_names or ()) if isinstance(name, str) and name.strip()]
    if not cleaned:
        return None
    for preferred in ("index.html", "index.htm", "asset.json", "slides.md"):
        for candidate in cleaned:
            if PurePosixPath(candidate.replace("\\", "/")).name.lower() == preferred:
                return candidate
    return cleaned[0]


def _prefix_text(content: str | None, entry_bytes: bytes | None) -> str:
    if content is not None:
        return content.lstrip("\ufeff").lstrip()[:1024]
    if entry_bytes:
        return entry_bytes[:2048].decode("utf-8", errors="ignore").lstrip("\ufeff").lstrip()[:1024]
    return ""


def _infer_kind_from_filename(
    filename: str,
    *,
    content: str | None,
    entry_bytes: bytes | None,
    language: str | None,
) -> tuple[ArtifactKind, str | None]:
    clean_lang = language.strip().lower() if isinstance(language, str) and language.strip() else None
    basename = PurePosixPath(filename.replace("\\", "/")).name.lower()
    suffix = Path(basename).suffix.lower()
    if basename == "asset.json":
        return "files", None
    if suffix in _HTML_EXTENSIONS:
        return "page", None
    if suffix in _MARKDOWN_EXTENSIONS:
        head = _prefix_text(content, entry_bytes).lower()
        if basename == "slides.md" or basename.endswith(".slides.md") or "<!-- aspect:" in head:
            return "slides", None
        return "markdown", None
    if suffix == ".svg":
        return "svg", None
    if suffix in _IMAGE_EXTENSIONS:
        return "image", None
    if suffix == ".pdf":
        return "pdf", None
    if suffix in _FILES_EXTENSIONS:
        return "files", None
    if suffix in _CODE_EXTENSION_LANGUAGES:
        return "code", clean_lang or _CODE_EXTENSION_LANGUAGES[suffix]
    if clean_lang:
        return "code", clean_lang
    return "files", None


def infer_artifact_kind(
    *,
    kind: str | None = None,
    entry_file: str | None = None,
    file_names: Sequence[str] | None = None,
    content: str | None = None,
    language: str | None = None,
    url: str | None = None,
    entry_bytes: bytes | None = None,
) -> tuple[ArtifactKind, str | None]:
    """Resolve ``(kind, language)`` from explicit input, filenames, URL, or inline content."""
    clean_lang = language.strip().lower() if isinstance(language, str) and language.strip() else None
    primary = _select_primary_filename(entry_file, file_names)

    if isinstance(kind, str) and kind.strip():
        valid_kind = validate_kind(kind)
        if valid_kind == "code" and not clean_lang and primary:
            suffix = Path(primary).suffix.lower()
            clean_lang = _CODE_EXTENSION_LANGUAGES.get(suffix)
        return valid_kind, clean_lang

    has_files = bool(file_names)
    if url and url.strip() and not has_files and content is None:
        return "link", None

    if primary is not None:
        return _infer_kind_from_filename(primary, content=content, entry_bytes=entry_bytes, language=clean_lang)

    head = _prefix_text(content, entry_bytes).lower()
    if head.startswith(("<!doctype html", "<html")):
        return "page", None
    if head.startswith("<svg") or (head.startswith("<?xml") and "<svg" in head):
        return "svg", None
    if "<!-- aspect:" in head:
        return "slides", None
    if clean_lang:
        return "code", clean_lang
    return "markdown", None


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


AUTO_SUMMARY_KINDS: frozenset[str] = frozenset({"page", "markdown", "slides", "files", "svg"})
_AUTO_SUMMARY_MAX_CHARS = 140
_JSON_SUMMARY_KEYS: tuple[str, ...] = ("note", "description", "summary")

_MD_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_REF_LINK_RE = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_DIVIDER_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_MD_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_MD_NOTE_RE = re.compile(r"^\s*notes?\s*:", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_MD_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+|>\s*)+")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_MD_INLINE_SYMBOL_RE = re.compile(r"[`*~#]+|(?<!\w)_+|_+(?!\w)")
_MD_STANDALONE_DASH_RE = re.compile(r"(?:^|\s)-(?=\s|$)")
_YAML_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+\s*:")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？])|(?<=[.!?])(?=\s|$)")


def _clip_summary(text: str, max_chars: int = _AUTO_SUMMARY_MAX_CHARS) -> str | None:
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    budget = max_chars - 1
    chunk = cleaned[:budget].rstrip()
    if (
        chunk
        and chunk[-1].isascii()
        and chunk[-1].isalnum()
        and cleaned[budget : budget + 1].isascii()
        and cleaned[budget : budget + 1].isalnum()
    ):
        last_space = chunk.rfind(" ")
        if last_space >= budget // 2:
            chunk = chunk[:last_space].rstrip()
    chunk = chunk.rstrip(" ,;:-—–，、；：")
    return f"{chunk}…" if chunk else cleaned[:budget] + "…"


def _strip_yaml_frontmatter(lines: list[str]) -> list[str]:
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines) or lines[idx].strip() != "---":
        return lines
    for end in range(idx + 1, len(lines)):
        if lines[end].strip() in ("---", "..."):
            block = lines[idx + 1 : end]
            if any(_YAML_KEY_RE.match(item.strip()) for item in block):
                return lines[end + 1 :]
            return lines
    return lines


def _clean_markdown_inline(line: str) -> str:
    cleaned = _MD_IMAGE_RE.sub("", line)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MD_REF_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MD_LIST_PREFIX_RE.sub("", cleaned)
    cleaned = _MD_INLINE_SYMBOL_RE.sub("", cleaned)
    cleaned = _MD_STANDALONE_DASH_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip()


def _join_sentences(first: str, second: str) -> str:
    if first.endswith(("。", "！", "？")):
        return f"{first}{second}"
    return f"{first} {second}"


def _pick_sentences(segments: list[str], max_chars: int) -> str | None:
    joined = " ".join(segments).strip()
    if not joined:
        return None
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(joined) if part.strip()]
    if not parts:
        return _clip_summary(joined, max_chars)
    selected = parts[0]
    if len(parts) > 1 and len(selected) < int(max_chars * 0.85):
        selected = _join_sentences(selected, parts[1])
    return _clip_summary(selected, max_chars)


def _extract_markdown_summary(
    text: str,
    *,
    is_slides: bool,
    max_chars: int = _AUTO_SUMMARY_MAX_CHARS,
) -> str | None:
    if not text:
        return None
    stripped_text = _MD_HTML_COMMENT_RE.sub("", text.lstrip("\ufeff"))
    lines = _strip_yaml_frontmatter(stripped_text.splitlines())
    body_segments: list[str] = []
    heading_segments: list[str] = []
    in_fence = False
    in_note = False

    for raw_line in lines:
        stripped = raw_line.strip()
        if _MD_FENCE_RE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _MD_DIVIDER_RE.match(stripped) or (is_slides and stripped == "--"):
            in_note = False
            continue
        if not stripped:
            continue
        if _MD_NOTE_RE.match(stripped):
            if is_slides:
                in_note = True
            continue
        if in_note:
            continue
        if _MD_TABLE_SEP_RE.match(stripped):
            continue
        heading_match = _MD_HEADING_RE.match(stripped)
        if heading_match:
            cleaned_heading = _clean_markdown_inline(heading_match.group(1))
            if cleaned_heading:
                heading_segments.append(cleaned_heading)
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            continue
        cleaned_line = _clean_markdown_inline(stripped)
        if cleaned_line:
            body_segments.append(cleaned_line)
            if sum(len(seg) for seg in body_segments) >= max_chars * 2:
                break

    if body_segments:
        return _pick_sentences(body_segments, max_chars)
    if heading_segments:
        return _clip_summary(" · ".join(heading_segments[:4]), max_chars)
    return None


def _extract_files_summary(
    entry_file: str,
    file_bytes: dict[str, bytes],
    *,
    max_chars: int = _AUTO_SUMMARY_MAX_CHARS,
) -> str | None:
    raw = file_bytes.get(entry_file)
    if entry_file.lower().endswith(".json") and raw:
        try:
            parsed = json.loads(raw.decode("utf-8-sig", errors="replace"))
        except (ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            for key in _JSON_SUMMARY_KEYS:
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    return _clip_summary(val, max_chars)
    names = sorted(file_bytes.keys())
    if not names:
        return None
    preview = ", ".join(names[:4])
    suffix = " 等" if len(names) > 4 else ""
    return _clip_summary(f"包含 {len(names)} 个文件：{preview}{suffix}", max_chars)


class _SvgSummaryParser(HTMLParser):
    """Extract ``<title>``, ``<desc>``, and fallback ``<text>`` snippets from SVG markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[str] = []
        self._buf: list[str] = []
        self._capture: str | None = None
        self.titles: list[str] = []
        self.descs: list[str] = []
        self.texts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower().rsplit(":", 1)[-1]
        self._stack.append(name)
        if self._capture == "text" and name == "tspan" and self._buf:
            self._buf.append(" ")
            return
        if self._capture is None and name in ("title", "desc", "text"):
            if not any(anc in ("style", "script") for anc in self._stack[:-1]):
                self._capture = name
                self._buf = []

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower().rsplit(":", 1)[-1]
        if self._capture == name:
            text = " ".join("".join(self._buf).split()).strip()
            if text:
                if name == "title":
                    self.titles.append(text)
                elif name == "desc":
                    self.descs.append(text)
                elif name == "text":
                    self.texts.append(text)
            self._capture = None
            self._buf = []
        while self._stack:
            popped = self._stack.pop()
            if popped == name:
                break

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buf.append(data)


def _extract_svg_summary(svg_text: str, *, max_chars: int = _AUTO_SUMMARY_MAX_CHARS) -> str | None:
    if not svg_text:
        return None
    parser = _SvgSummaryParser()
    parser.feed(svg_text)
    parser.close()
    meta_parts: list[str] = []
    if parser.titles:
        meta_parts.append(parser.titles[0])
    if parser.descs and (not meta_parts or parser.descs[0].lower() != meta_parts[0].lower()):
        meta_parts.append(parser.descs[0])
    if meta_parts:
        return _clip_summary(" — ".join(meta_parts), max_chars)
    deduped: list[str] = []
    for item in parser.texts:
        if item not in deduped:
            deduped.append(item)
        if len(deduped) >= 6:
            break
    if deduped:
        return _clip_summary(" · ".join(deduped), max_chars)
    return None


def extract_auto_summary(kind: str, entry_file: str, file_bytes: dict[str, bytes]) -> str | None:
    """Extract a concise single-paragraph plain-text summary when none was supplied."""
    if kind == "page":
        raw = file_bytes.get(entry_file)
        if not raw:
            return None
        return extract_html_search_summary(raw.decode("utf-8", errors="replace"))
    if kind in ("markdown", "slides"):
        raw = file_bytes.get(entry_file)
        if not raw:
            return None
        return _extract_markdown_summary(raw.decode("utf-8", errors="replace"), is_slides=(kind == "slides"))
    if kind == "files":
        return _extract_files_summary(entry_file, file_bytes)
    if kind == "svg":
        raw = file_bytes.get(entry_file)
        if not raw:
            return None
        return _extract_svg_summary(raw.decode("utf-8", errors="replace"))
    return None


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
