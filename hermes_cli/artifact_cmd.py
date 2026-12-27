"""``hermes artifact`` CLI handler (publish, edit, list, read) with ``--json`` support."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

from hermes_cli.artifacts import (
    ARTIFACT_KINDS,
    ArtifactEditConflictError,
    ArtifactError,
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactVersionConflictError,
    infer_artifact_kind,
)


def _parse_file_spec(spec: str) -> dict[str, Any]:
    """Parse ``<local_path>``, ``<local_path>:<rel_dest>``, or ``<rel_dest>=<local_path>``."""
    raw = spec.strip()
    local_str: str
    dest_rel: str
    if "=" in raw:
        dest_rel, local_str = raw.split("=", 1)
    else:
        colon_idx = raw.rfind(":")
        # Avoid splitting Windows drive prefixes such as ``C:\file.html``.
        if colon_idx > 1:
            local_str, dest_rel = raw[:colon_idx], raw[colon_idx + 1 :]
        else:
            local_str = raw
            dest_rel = Path(raw).name

    local_path = Path(local_str).expanduser()
    data = local_path.read_bytes()
    try:
        text = data.decode("utf-8")
        return {"as": dest_rel.strip(), "content": text}
    except UnicodeDecodeError:
        return {"as": dest_rel.strip(), "content_base64": base64.b64encode(data).decode("ascii")}


def _print_output(data: Any, as_json: bool, plain_text: str) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(plain_text)


def _entry_bytes_from_files(files: list[dict[str, Any]] | None, entry_file: str | None) -> bytes | None:
    if not files:
        return None
    target = None
    if entry_file:
        target = next((item for item in files if item.get("as") == entry_file), None)
    if target is None:
        target = files[0]
    if target.get("content") is not None:
        return str(target["content"]).encode("utf-8")
    if target.get("content_base64") is not None:
        return base64.b64decode(str(target["content_base64"]))
    return None


def _cmd_publish(args: argparse.Namespace) -> None:
    store = ArtifactStore()
    files = [_parse_file_spec(spec) for spec in (args.file or [])] if args.file else None
    content = args.content
    if args.stdin and content is None:
        content = sys.stdin.read()

    existing: dict[str, Any] | None = None
    if args.slug:
        try:
            existing = store.get_detail(args.slug)
        except ArtifactNotFoundError:
            existing = None

    title = args.title
    if not title and existing is not None:
        title = existing["title"]
    elif not title and args.slug:
        raise ArtifactNotFoundError(f"artifact not found: {args.slug}")
    if not title:
        raise ArtifactError("--title is required when publishing a new artifact")

    if args.kind is not None:
        resolved_kind, resolved_lang = infer_artifact_kind(
            kind=args.kind,
            entry_file=args.entry_file,
            file_names=[item["as"] for item in files] if files else None,
            content=content,
            language=args.language,
            url=args.url,
        )
    elif existing is not None:
        resolved_kind = existing["kind"]
        resolved_lang = args.language if args.language is not None else existing.get("language")
    else:
        resolved_kind, resolved_lang = infer_artifact_kind(
            entry_file=args.entry_file,
            file_names=[item["as"] for item in files] if files else None,
            content=content,
            language=args.language,
            url=args.url,
            entry_bytes=_entry_bytes_from_files(files, args.entry_file),
        )

    session_id = args.session_id or (os.environ.get("HERMES_SESSION_ID") or "").strip() or None

    detail, created = store.publish(
        title=title,
        kind=resolved_kind,
        source=args.source,
        slug=args.slug,
        base_version=args.base_version,
        icon=args.icon,
        summary=args.summary,
        project=args.project,
        session_id=session_id,
        session_title=args.session_title,
        label=args.label,
        entry_file=args.entry_file,
        content=content,
        files=files,
        mode=args.mode,
        remove=args.remove or [],
        language=resolved_lang,
        url=args.url,
    )
    verb = "Created" if created else "Updated"
    _print_output(
        detail,
        args.json,
        f"{verb} artifact {detail['slug']} (v{detail['current_version']}, {detail['kind']}): {detail['title']}",
    )


def _load_edits(args: argparse.Namespace) -> list[dict[str, str]]:
    edits: list[dict[str, str]] = []
    if args.edits_file:
        raw = json.loads(Path(args.edits_file).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, list):
            raise ArtifactError("--edits-file must contain a JSON array of {old_text, new_text}")
        edits.extend(raw)
    if args.edits_json:
        raw = json.loads(args.edits_json)
        if not isinstance(raw, list):
            raise ArtifactError("--edits-json must be a JSON array of {old_text, new_text}")
        edits.extend(raw)
    if args.old is not None or args.new is not None:
        if args.old is None or args.new is None:
            raise ArtifactError("--old and --new must be provided together")
        edits.append({"old_text": args.old, "new_text": args.new})
    return edits


def _cmd_edit(args: argparse.Namespace) -> None:
    store = ArtifactStore()
    edits = _load_edits(args)
    kwargs: dict[str, Any] = {
        "slug": args.slug,
        "base_version": args.base_version,
        "edits": edits,
        "path": args.path,
        "title": args.title,
        "label": args.label,
    }
    if args.project is not None:
        kwargs["project"] = args.project
    detail = store.edit_version(**kwargs)
    _print_output(
        detail,
        args.json,
        f"Edited artifact {detail['slug']} -> v{detail['current_version']}: {detail['title']}",
    )


def _cmd_list(args: argparse.Namespace) -> None:
    store = ArtifactStore()
    kinds = [k.strip().lower() for k in args.kind.split(",") if k.strip()] if args.kind else None
    result = store.list_artifacts(
        q=args.q,
        kinds=kinds,
        source=args.source,
        project=args.project,
        session_id=args.session_id,
        limit=args.limit,
        offset=args.offset,
    )
    lines = [
        f"{item['slug']}  v{item['current_version']}  [{item['kind']}/{item['source']}]  {item['title']}"
        for item in result["items"]
    ]
    plain = "\n".join(lines) if lines else "No artifacts found."
    _print_output(result, args.json, plain)


def _cmd_read(args: argparse.Namespace) -> None:
    store = ArtifactStore()
    detail = store.get_detail(args.slug)
    if args.meta:
        _print_output(
            detail,
            args.json,
            f"{detail['slug']} (v{detail['current_version']}, {detail['kind']}): {detail['title']}",
        )
        return
    version = args.version if args.version is not None else int(detail["current_version"])
    payload = store.read_content(args.slug, version, args.path)
    _print_output(payload, args.json, str(payload["content"]))


_ACTION_HANDLERS = {
    "publish": _cmd_publish,
    "edit": _cmd_edit,
    "list": _cmd_list,
    "read": _cmd_read,
}


def register_cli(parser: argparse.ArgumentParser) -> None:
    """Register ``publish``, ``edit``, ``list``, and ``read`` subcommands on *parser*."""
    sub = parser.add_subparsers(dest="artifact_action")

    pub = sub.add_parser("publish", help="Publish a new artifact or an immutable next version")
    pub.add_argument("--title", help="Artifact display title")
    pub.add_argument(
        "--kind",
        choices=list(ARTIFACT_KINDS),
        default=None,
        help="Artifact kind (auto-inferred from files/content when omitted)",
    )
    pub.add_argument("--source", choices=["published", "auto"], default="published")
    pub.add_argument("--slug", help="Existing or custom slug")
    pub.add_argument("--base-version", type=int, dest="base_version", help="Expected current version (optimistic lock)")
    pub.add_argument("--entry", "--entry-file", dest="entry_file", help="Entry relative file path")
    pub.add_argument("--file", action="append", help="Attach file (<local_path> or <local_path>:<rel_dest>)")
    pub.add_argument("--content", help="Inline UTF-8 entry file content")
    pub.add_argument("--stdin", action="store_true", help="Read entry file content from stdin")
    pub.add_argument("--mode", choices=["patch", "replace"], default="patch", help="Multi-file update mode")
    pub.add_argument("--remove", action="append", help="Relative path to remove in patch mode")
    pub.add_argument("--project", help="Project or folder tag")
    pub.add_argument("--summary", help="Search summary (HTML pages auto-extract meta hermes:search)")
    pub.add_argument("--icon", help="Icon identifier")
    pub.add_argument("--label", help="Version label")
    pub.add_argument("--session-id", dest="session_id", help="Originating session ID")
    pub.add_argument("--session-title", dest="session_title", help="Originating session title")
    pub.add_argument("--language", help="Code language (for kind=code)")
    pub.add_argument("--url", help="External URL (for kind=link)")
    pub.add_argument("--json", action="store_true", help="Print JSON output")

    edit = sub.add_parser("edit", help="Apply optimistic-locked exact text replacements to create v(N+1)")
    edit.add_argument("slug", help="Artifact slug")
    edit.add_argument("--base-version", type=int, required=True, dest="base_version", help="Expected current version")
    edit.add_argument("--path", help="Relative path inside the version (defaults to entry_file)")
    edit.add_argument("--old", help="Exact text to replace (must appear once)")
    edit.add_argument("--new", help="Replacement text")
    edit.add_argument("--edits-json", dest="edits_json", help="JSON array of {old_text, new_text} edits")
    edit.add_argument("--edits-file", dest="edits_file", help="Path to JSON file containing edits array")
    edit.add_argument("--title", help="Optional updated title")
    edit.add_argument("--label", help="Optional version label")
    edit.add_argument("--project", help="Optional updated project")
    edit.add_argument("--json", action="store_true", help="Print JSON output")

    lst = sub.add_parser("list", help="Search and list artifacts in the library")
    lst.add_argument("-q", "--query", dest="q", help="Full-text search query")
    lst.add_argument("--kind", help="Comma-separated kinds filter")
    lst.add_argument("--source", choices=["all", "published", "auto"], default="all")
    lst.add_argument("--project", help="Filter by project")
    lst.add_argument("--session-id", dest="session_id", help="Filter by session ID")
    lst.add_argument("--limit", type=int, default=50)
    lst.add_argument("--offset", type=int, default=0)
    lst.add_argument("--json", action="store_true", help="Print JSON output")

    rd = sub.add_parser("read", help="Read an artifact version's content or metadata")
    rd.add_argument("slug", help="Artifact slug")
    rd.add_argument("--version", type=int, help="Version number (defaults to current_version)")
    rd.add_argument("--path", help="Relative file path (defaults to entry_file)")
    rd.add_argument("--meta", action="store_true", help="Output artifact metadata instead of file content")
    rd.add_argument("--json", action="store_true", help="Print JSON output")


def artifact_command(args: argparse.Namespace) -> None:
    """Dispatch ``hermes artifact <action>``."""
    action = getattr(args, "artifact_action", None)
    handler = _ACTION_HANDLERS.get(action or "")
    if handler is None:
        print("Usage: hermes artifact {publish,edit,list,read} [options]", file=sys.stderr)
        sys.exit(2)
    as_json = bool(getattr(args, "json", False))
    try:
        handler(args)
    except ArtifactVersionConflictError as exc:
        if as_json:
            print(json.dumps({"error": "version_conflict", "current_version": exc.current_version}))
        else:
            print(f"Error: version conflict (current_version={exc.current_version})", file=sys.stderr)
        sys.exit(1)
    except ArtifactEditConflictError as exc:
        if as_json:
            print(json.dumps({"error": "edit_conflict", "detail": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except (ArtifactError, OSError, json.JSONDecodeError) as exc:
        if as_json:
            print(json.dumps({"error": "artifact_error", "detail": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
