#!/usr/bin/env python3
"""Mirror signed Hermes-CN-Core runtime releases to a public CNB Release repo.

Uses CNB's OpenAPI pre-signed upload flow without third-party dependencies:
  1. GET  /{cnb_repo}/-/releases/tags/{tag}  (or POST /{cnb_repo}/-/releases)
  2. POST /{cnb_repo}/-/releases/{release_id}/asset-upload-url
  3. PUT  <upload_url>  (raw binary stream, NO Authorization header)
  4. POST <verify_url>  (Authorization: Bearer <CNB_RELEASE_TOKEN>)
  5. HEAD https://cnb.cool/{cnb_repo}/-/releases/download/{tag}/{asset_name}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SAFE_CNB_REPO = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]*(?:/[0-9A-Za-z][0-9A-Za-z._-]*)+$")
SAFE_RUNTIME_TAG = re.compile(
    r"^runtime-v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
SAFE_ASSET = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,254}$")
MAX_TTL_DAYS = 180
USER_AGENT = "hermes-cn-runtime-sync/1"


@dataclass(frozen=True)
class SyncOptions:
    cnb_repo: str
    tag: str
    cnb_api_base: str = "https://api.cnb.cool"
    cnb_web_base: str = "https://cnb.cool"
    name: str = ""
    body: str = ""
    target_commitish: str = "main"
    prerelease: bool = False
    overwrite: bool = False
    ttl: int = 0
    assets_dir: str = ""
    github_repo: str = ""
    verify_head: bool = True
    allow_http_for_test: bool = False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _default_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def parse_args(argv: list[str]) -> SyncOptions:
    parser = argparse.ArgumentParser(description="Mirror runtime release assets to CNB")
    parser.add_argument("--cnb-repo", default=os.environ.get("CNB_TARGET_REPO", ""))
    parser.add_argument(
        "--cnb-api-base",
        default=os.environ.get("CNB_API_BASE", "https://api.cnb.cool"),
    )
    parser.add_argument(
        "--cnb-web-base",
        default=os.environ.get("CNB_WEB_BASE", "https://cnb.cool"),
    )
    parser.add_argument("--tag", required=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--body", default="")
    parser.add_argument("--target-commitish", default="main")
    parser.add_argument("--prerelease", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--ttl", type=int, default=0)
    parser.add_argument("--assets-dir", default="")
    parser.add_argument("--github-repo", default="")
    parser.add_argument("--skip-verify-head", action="store_true")
    ns = parser.parse_args(argv)
    return SyncOptions(
        cnb_repo=ns.cnb_repo.strip(),
        tag=ns.tag.strip(),
        cnb_api_base=ns.cnb_api_base.rstrip("/"),
        cnb_web_base=ns.cnb_web_base.rstrip("/"),
        name=ns.name,
        body=ns.body,
        target_commitish=ns.target_commitish,
        prerelease=bool(ns.prerelease),
        overwrite=bool(ns.overwrite),
        ttl=ns.ttl,
        assets_dir=ns.assets_dir.strip(),
        github_repo=ns.github_repo.strip(),
        verify_head=not ns.skip_verify_head,
    )


def validate_options(opts: SyncOptions, token: str) -> None:
    if not token or not token.strip():
        raise ValueError("CNB_RELEASE_TOKEN is required")
    if not SAFE_CNB_REPO.match(opts.cnb_repo):
        raise ValueError(f"Invalid CNB repo slug: {opts.cnb_repo}")
    if not SAFE_RUNTIME_TAG.match(opts.tag):
        raise ValueError(f"Invalid runtime release tag: {opts.tag}")
    if opts.ttl < 0 or opts.ttl > MAX_TTL_DAYS:
        raise ValueError(f"ttl must be between 0 and {MAX_TTL_DAYS} (0 = permanent)")
    if bool(opts.assets_dir) == bool(opts.github_repo):
        raise ValueError("Specify exactly one of --assets-dir or --github-repo")
    for label, value in (("cnb_api_base", opts.cnb_api_base), ("cnb_web_base", opts.cnb_web_base)):
        parsed = urllib.parse.urlparse(value)
        if not opts.allow_http_for_test and parsed.scheme != "https":
            raise ValueError(f"{label} must use HTTPS: {value}")
        if not parsed.netloc:
            raise ValueError(f"{label} must include a host: {value}")


def _cnb_headers(token: str, has_json: bool = False) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.cnb.api+json",
        "User-Agent": USER_AGENT,
    }
    if has_json:
        headers["Content-Type"] = "application/json"
    return headers


def _http_call(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    headers: dict[str, str],
    data: Any = None,
    timeout: int = 300,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        body = err.read() if err.fp is not None else b""
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, resp_headers, body


def ensure_cnb_release(
    opts: SyncOptions,
    token: str,
    opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any]:
    client = opener or _default_opener()
    encoded_tag = urllib.parse.quote(opts.tag, safe="")
    tag_url = f"{opts.cnb_api_base}/{opts.cnb_repo}/-/releases/tags/{encoded_tag}"
    status, _, body = _http_call(client, "GET", tag_url, _cnb_headers(token), timeout=60)
    if status == 200:
        return json.loads(body.decode("utf-8"))
    if status != 404:
        raise RuntimeError(
            f"CNB lookup release {opts.tag} failed ({status}): {body.decode('utf-8', 'replace')}"
        )

    create_url = f"{opts.cnb_api_base}/{opts.cnb_repo}/-/releases"
    payload = json.dumps(
        {
            "tag_name": opts.tag,
            "name": opts.name or opts.tag,
            "body": opts.body or f"Mirrored signed runtime release {opts.tag}.",
            "draft": False,
            "prerelease": opts.prerelease,
            "make_latest": "false",
            "target_commitish": opts.target_commitish or "main",
        }
    ).encode("utf-8")
    c_status, _, c_body = _http_call(
        client, "POST", create_url, _cnb_headers(token, has_json=True), data=payload, timeout=60
    )
    if c_status not in (200, 201):
        raise RuntimeError(
            f"CNB create release {opts.tag} failed ({c_status}): {c_body.decode('utf-8', 'replace')}"
        )
    return json.loads(c_body.decode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def upload_asset_to_cnb(
    opts: SyncOptions,
    token: str,
    release_id: str,
    file_path: Path,
    opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any]:
    client = opener or _default_opener()
    asset_name = file_path.name
    if not SAFE_ASSET.match(asset_name):
        raise ValueError(f"Unsafe asset filename: {asset_name}")
    size = file_path.stat().st_size
    if size <= 0:
        raise ValueError(f"Refusing to upload empty file: {asset_name}")

    encoded_id = urllib.parse.quote(release_id, safe="")
    url_req = f"{opts.cnb_api_base}/{opts.cnb_repo}/-/releases/{encoded_id}/asset-upload-url"
    req_body = json.dumps(
        {
            "asset_name": asset_name,
            "overwrite": opts.overwrite,
            "size": size,
            "ttl": opts.ttl,
        }
    ).encode("utf-8")
    u_status, _, u_body = _http_call(
        client, "POST", url_req, _cnb_headers(token, has_json=True), data=req_body, timeout=60
    )
    if u_status not in (200, 201):
        raise RuntimeError(
            f"CNB asset-upload-url failed for {asset_name} ({u_status}): "
            f"{u_body.decode('utf-8', 'replace')}"
        )
    upload_meta = json.loads(u_body.decode("utf-8"))
    upload_url = upload_meta.get("upload_url", "")
    verify_url = upload_meta.get("verify_url", "")
    if not upload_url or not verify_url:
        raise RuntimeError(f"CNB asset-upload-url missing upload_url/verify_url for {asset_name}")

    # Step 3: Stream raw binary to object storage without Authorization header.
    with file_path.open("rb") as stream:
        put_status, _, put_body = _http_call(
            client,
            "PUT",
            upload_url,
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            },
            data=stream,
            timeout=900,
        )
    if not (200 <= put_status < 300):
        raise RuntimeError(
            f"CNB asset PUT failed for {asset_name} ({put_status}): "
            f"{put_body.decode('utf-8', 'replace')}"
        )

    # Step 4: Confirm upload so CNB attaches the object to the release.
    parsed_verify = urllib.parse.urlparse(verify_url)
    query = urllib.parse.parse_qs(parsed_verify.query, keep_blank_values=True)
    if opts.ttl > 0 and "ttl" not in query:
        query["ttl"] = [str(opts.ttl)]
        verify_url = urllib.parse.urlunparse(
            parsed_verify._replace(query=urllib.parse.urlencode(query, doseq=True))
        )
    v_status, _, v_body = _http_call(client, "POST", verify_url, _cnb_headers(token), timeout=60)
    if not (200 <= v_status < 300):
        raise RuntimeError(
            f"CNB asset verify failed for {asset_name} ({v_status}): "
            f"{v_body.decode('utf-8', 'replace')}"
        )

    public_url = (
        f"{opts.cnb_web_base}/{opts.cnb_repo}/-/releases/download/"
        f"{urllib.parse.quote(opts.tag, safe='')}/{urllib.parse.quote(asset_name, safe='')}"
    )
    if opts.verify_head:
        h_status, h_headers, _ = _http_call(
            client, "HEAD", public_url, {"User-Agent": USER_AGENT}, timeout=30
        )
        if h_status != 200:
            raise RuntimeError(f"Post-upload public HEAD failed for {public_url}: HTTP {h_status}")
        reported_len = int(h_headers.get("content-length", "-1"))
        if reported_len != size:
            raise RuntimeError(
                f"Post-upload Content-Length mismatch for {asset_name}: "
                f"expected {size}, got {reported_len}"
            )

    return {
        "assetName": asset_name,
        "size": size,
        "sha256": _sha256_file(file_path),
        "publicUrl": public_url,
    }


def sync_runtime_to_cnb(
    opts: SyncOptions,
    token: str,
    opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any]:
    validate_options(opts, token)
    client = opener or _default_opener()

    temp_ctx = (
        tempfile.TemporaryDirectory(prefix="hermes-core-cnb-sync-") if opts.github_repo else None
    )
    try:
        if temp_ctx is not None:
            asset_root = Path(temp_ctx.name)
            dl = subprocess.run(
                [
                    "gh",
                    "release",
                    "download",
                    opts.tag,
                    "--repo",
                    opts.github_repo,
                    "--dir",
                    str(asset_root),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=900,
            )
            if dl.returncode != 0:
                detail = (dl.stderr or dl.stdout or "").strip()
                raise RuntimeError(f"gh release download failed: {detail}")
        else:
            asset_root = Path(opts.assets_dir)

        entries = sorted(
            p for p in asset_root.iterdir() if p.is_file() and SAFE_ASSET.match(p.name)
        )
        if not entries:
            raise RuntimeError(f"No uploadable files found in {asset_root}")

        release = ensure_cnb_release(opts, token, client)
        release_id = str(release.get("id", "")).strip()
        if not release_id:
            raise RuntimeError(f"CNB release response missing id for {opts.tag}")

        existing_names = {
            asset["name"]
            for asset in (release.get("assets") or [])
            if isinstance(asset, dict) and isinstance(asset.get("name"), str)
        }
        uploaded: list[dict[str, Any]] = []
        skipped: list[str] = []
        for entry in entries:
            if not opts.overwrite and entry.name in existing_names:
                skipped.append(entry.name)
                continue
            uploaded.append(upload_asset_to_cnb(opts, token, release_id, entry, client))

        return {
            "cnbRepo": opts.cnb_repo,
            "tag": opts.tag,
            "releaseId": release_id,
            "uploaded": uploaded,
            "skipped": skipped,
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    try:
        opts = parse_args(sys.argv[1:] if argv is None else argv)
        token = os.environ.get("CNB_RELEASE_TOKEN", "")
        result = sync_runtime_to_cnb(opts, token)
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
        return 0
    except (
        ValueError,
        RuntimeError,
        OSError,
        urllib.error.URLError,
        json.JSONDecodeError,
        subprocess.TimeoutExpired,
    ) as exc:
        sys.stderr.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
